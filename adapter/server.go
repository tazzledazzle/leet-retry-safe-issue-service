package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/tls"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"mime"
	"net"
	"net/http"
	"net/url"
	"strconv"
	"strings"
	"time"
)

const (
	maxRequestBody  = 64 << 10
	maxResponseBody = 4 << 20
)

type Config struct {
	Upstream      *url.URL
	UpstreamTLS   *tls.Config // nil uses the system roots
	InternalToken string
	JWTSecret     []byte
	MaxInFlight   int
	Timeout       time.Duration
	RatePerSecond float64 // per user
	Burst         int
	SecureCookies bool // set when TLS ends at a proxy in front of the adapter
}

type adapter struct {
	cfg         Config
	client      *http.Client
	slots       chan struct{}
	userLimiter *limiter
	ipLimiter   *limiter // login and failed authentication
	metrics     *metrics
	started     time.Time
}

type Adapter struct {
	Public  http.Handler
	Metrics http.Handler // serve on a private port
}

func NewAdapter(cfg Config) Adapter {
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.Proxy = nil
	transport.MaxIdleConnsPerHost = cfg.MaxInFlight
	transport.TLSClientConfig = cfg.UpstreamTLS
	a := &adapter{
		cfg: cfg,
		client: &http.Client{
			Transport:     transport,
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		},
		slots:       make(chan struct{}, cfg.MaxInFlight),
		userLimiter: newLimiter(cfg.RatePerSecond, cfg.Burst),
		ipLimiter:   newLimiter(cfg.RatePerSecond, cfg.Burst),
		started:     time.Now(),
	}
	a.metrics = newMetrics(func() float64 { return float64(len(a.slots)) })

	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) })
	mux.HandleFunc("GET /readyz", a.ready)
	mux.Handle("POST /v1/projects/{project}/issues", a.api(a.create))
	mux.Handle("GET /v1/projects/{project}/issues", a.api(a.list))
	mux.Handle("GET /v1/projects/{project}/issues/{issue}", a.api(a.get))
	mux.Handle("PATCH /v1/projects/{project}/issues/{issue}/status", a.api(a.transition))
	ui := a.observe(http.HandlerFunc(a.ui))
	mux.Handle("GET /ui/", ui)
	mux.Handle("POST /ui/", ui)

	// Rejects cross-site browser writes, which would otherwise carry the cookie.
	protected := http.NewCrossOriginProtection().Handler(mux)
	public := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.TLS != nil {
			w.Header().Set("Strict-Transport-Security", "max-age=31536000")
		}
		protected.ServeHTTP(w, r)
	})
	return Adapter{Public: public, Metrics: a.metrics.handler()}
}

type endpoint func(w http.ResponseWriter, r *http.Request, user string)

// observe applies what every route needs: request ID, load shedding, a
// deadline, metrics and an access log.
func (a *adapter) observe(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		id := newRequestID()
		rec := &recorder{ResponseWriter: w, status: http.StatusOK}
		rec.Header().Set("X-Request-ID", id)
		rec.Header().Set("Cache-Control", "no-store")
		defer func() {
			elapsed := time.Since(start)
			a.metrics.requests.WithLabelValues(r.Pattern, strconv.Itoa(rec.status)).Inc()
			a.metrics.duration.WithLabelValues(r.Pattern).Observe(elapsed.Seconds())
			slog.Info("request", "id", id, "method", r.Method, "route", r.Pattern,
				"status", rec.status, "user", rec.user, "ms", elapsed.Milliseconds())
		}()

		select {
		case a.slots <- struct{}{}:
			defer func() { <-a.slots }()
		default:
			a.metrics.shed.Inc()
			rec.Header().Set("Retry-After", "1")
			writeError(rec, http.StatusServiceUnavailable, "overloaded", "server is busy")
			return
		}

		ctx, cancel := context.WithTimeout(r.Context(), a.cfg.Timeout)
		defer cancel()
		ctx = context.WithValue(ctx, requestIDKey{}, id)
		next.ServeHTTP(rec, r.WithContext(ctx))
	})
}

// api authenticates bearer tokens. It never reads cookies.
func (a *adapter) api(next endpoint) http.Handler {
	return a.observe(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		token, found := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
		user, err := verifyToken(token, a.cfg.JWTSecret, time.Now())
		if !found || err != nil {
			if !a.allow(w, a.ipLimiter, clientIP(r)) {
				return
			}
			w.Header().Set("WWW-Authenticate", "Bearer")
			writeError(w, http.StatusUnauthorized, "unauthorized", errUnauthorized.Error())
			return
		}
		noteUser(w, user)
		if a.allow(w, a.userLimiter, user) {
			next(w, r, user)
		}
	}))
}

func (a *adapter) allow(w http.ResponseWriter, l *limiter, key string) bool {
	if l.allow(key, time.Now()) {
		return true
	}
	a.metrics.limited.Inc()
	w.Header().Set("Retry-After", "1")
	writeError(w, http.StatusTooManyRequests, "rate_limited", "too many requests")
	return false
}

// clientIP uses the socket address; forwarded headers can be forged.
func clientIP(r *http.Request) string {
	host, _, err := net.SplitHostPort(r.RemoteAddr)
	if err != nil {
		return r.RemoteAddr
	}
	return host
}

func noteUser(w http.ResponseWriter, user string) {
	if rec, ok := w.(*recorder); ok {
		rec.user = user
	}
}

func (a *adapter) create(w http.ResponseWriter, r *http.Request, user string) {
	keys := r.Header.Values("Idempotency-Key")
	if len(keys) != 1 || keys[0] == "" || len(keys[0]) > 255 {
		writeError(w, http.StatusBadRequest, "invalid_request", "exactly one Idempotency-Key of 1-255 characters is required")
		return
	}
	body, ok := readJSON(w, r)
	if ok {
		a.forward(w, r, apiUpstream(r), user, body, http.Header{"Idempotency-Key": {keys[0]}})
	}
}

func (a *adapter) list(w http.ResponseWriter, r *http.Request, user string) {
	a.forward(w, r, apiUpstream(r), user, nil, nil)
}

func (a *adapter) get(w http.ResponseWriter, r *http.Request, user string) {
	a.forward(w, r, apiUpstream(r), user, nil, nil)
}

func (a *adapter) transition(w http.ResponseWriter, r *http.Request, user string) {
	match := r.Header.Get("If-Match")
	if match == "" {
		writeError(w, http.StatusPreconditionRequired, "precondition_required", `If-Match is required, for example "3"`)
		return
	}
	version, ok := parseETag(match)
	if !ok {
		writeError(w, http.StatusBadRequest, "invalid_request", `If-Match must be a single quoted version such as "3"`)
		return
	}
	body, ok := readJSON(w, r)
	if ok {
		a.forward(w, r, apiUpstream(r), user, body, http.Header{"X-Expected-Version": {version}})
	}
}

func (a *adapter) ready(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), 2*time.Second)
	defer cancel()
	req, _ := http.NewRequestWithContext(ctx, http.MethodGet, a.cfg.Upstream.JoinPath("readyz").String(), nil)
	res, err := a.client.Do(req)
	if err != nil {
		w.WriteHeader(http.StatusServiceUnavailable)
		return
	}
	defer res.Body.Close()
	w.WriteHeader(res.StatusCode)
}

func apiUpstream(r *http.Request) []string {
	segments := []string{"internal", "projects", url.PathEscape(r.PathValue("project")), "issues"}
	if issue := r.PathValue("issue"); issue != "" {
		segments = append(segments, url.PathEscape(issue))
		if r.Method == http.MethodPatch {
			segments = append(segments, "status")
		}
	}
	return segments
}

// forward builds a brand-new upstream request, so client headers can never
// impersonate the identity headers. It does not retry: clients do, safely,
// with their idempotency key.
func (a *adapter) forward(w http.ResponseWriter, r *http.Request, segments []string, user string, body []byte, extra http.Header) {
	// PathValue is decoded; reject anything that would change the route shape.
	for _, v := range []string{r.PathValue("project"), r.PathValue("issue")} {
		if v == "." || v == ".." || strings.ContainsAny(v, `/\%?#`) {
			writeError(w, http.StatusNotFound, "not_found", "not found")
			return
		}
	}
	target := a.cfg.Upstream.JoinPath(segments...)
	target.RawQuery = r.URL.RawQuery

	req, err := http.NewRequestWithContext(r.Context(), r.Method, target.String(), bytes.NewReader(body))
	if err != nil {
		writeError(w, http.StatusBadRequest, "invalid_request", "malformed request")
		return
	}
	req.Header.Set("Content-Type", "application/json")
	for name, values := range extra {
		req.Header[name] = values
	}
	req.Header.Set("X-Internal-Token", a.cfg.InternalToken)
	req.Header.Set("X-User-ID", user)
	id, _ := r.Context().Value(requestIDKey{}).(string)
	req.Header.Set("X-Request-ID", id)

	res, err := a.client.Do(req)
	if err != nil {
		upstreamError(w, id, err)
		return
	}
	defer res.Body.Close()
	payload, err := io.ReadAll(io.LimitReader(res.Body, maxResponseBody+1))
	if err != nil || len(payload) > maxResponseBody {
		upstreamError(w, id, errors.Join(err, errors.New("unreadable or oversized upstream response")))
		return
	}
	for _, name := range []string{"Content-Type", "ETag", "Idempotent-Replayed", "Retry-After", "Location"} {
		if v := res.Header.Get(name); v != "" {
			w.Header().Set(name, v)
		}
	}
	w.WriteHeader(res.StatusCode)
	_, _ = w.Write(payload)
}

// upstreamError reports an unknown outcome: the write may have committed.
func upstreamError(w http.ResponseWriter, id string, err error) {
	slog.Error("upstream", "id", id, "error", err)
	w.Header().Set("Retry-After", "1")
	if errors.Is(err, context.DeadlineExceeded) {
		writeError(w, http.StatusGatewayTimeout, "timeout", "the service did not answer in time")
		return
	}
	writeError(w, http.StatusBadGateway, "bad_gateway", "the service is unavailable")
}

func readBody(w http.ResponseWriter, r *http.Request, want string) ([]byte, bool) {
	if media, _, err := mime.ParseMediaType(r.Header.Get("Content-Type")); err != nil || media != want {
		writeError(w, http.StatusUnsupportedMediaType, "unsupported_media_type", "Content-Type must be "+want)
		return nil, false
	}
	body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxRequestBody))
	var tooLarge *http.MaxBytesError
	switch {
	case errors.As(err, &tooLarge):
		writeError(w, http.StatusRequestEntityTooLarge, "too_large", "body is too large")
	case err != nil:
		writeError(w, http.StatusBadRequest, "invalid_request", "unreadable body")
	default:
		return body, true
	}
	return nil, false
}

func readJSON(w http.ResponseWriter, r *http.Request) ([]byte, bool) {
	body, ok := readBody(w, r, "application/json")
	if ok && !json.Valid(body) {
		writeError(w, http.StatusBadRequest, "invalid_request", "body is not valid JSON")
		return nil, false
	}
	return body, ok
}

// parseETag accepts exactly one strong tag holding a number: "3".
func parseETag(s string) (string, bool) {
	if len(s) < 3 || len(s) > 11 || s[0] != '"' || s[len(s)-1] != '"' {
		return "", false
	}
	version := s[1 : len(s)-1]
	if version[0] == '0' || strings.Trim(version, "0123456789") != "" {
		return "", false
	}
	return version, true
}

func writeError(w http.ResponseWriter, status int, code, message string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]any{"error": map[string]string{"code": code, "message": message}})
}

type requestIDKey struct{}

func newRequestID() string {
	var b [16]byte
	_, _ = rand.Read(b[:])
	return hex.EncodeToString(b[:])
}

type recorder struct {
	http.ResponseWriter
	status int
	user   string
}

func (r *recorder) WriteHeader(status int) {
	r.status = status
	r.ResponseWriter.WriteHeader(status)
}
