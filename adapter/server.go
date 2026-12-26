package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"mime"
	"net/http"
	"net/url"
	"strings"
	"time"
)

const (
	maxRequestBody  = 64 << 10
	maxResponseBody = 4 << 20
)

type Config struct {
	Upstream      *url.URL
	InternalToken string
	JWTSecret     []byte
	MaxInFlight   int
	Timeout       time.Duration
}

type adapter struct {
	cfg    Config
	client *http.Client
	slots  chan struct{}
}

func NewHandler(cfg Config) http.Handler {
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.Proxy = nil
	transport.MaxIdleConnsPerHost = cfg.MaxInFlight
	a := &adapter{
		cfg: cfg,
		client: &http.Client{
			Transport:     transport,
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
		},
		slots: make(chan struct{}, cfg.MaxInFlight),
	}

	mux := http.NewServeMux()
	mux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusOK) })
	mux.HandleFunc("GET /readyz", a.ready)
	mux.Handle("POST /v1/projects/{project}/issues", a.api(a.create))
	mux.Handle("GET /v1/projects/{project}/issues", a.api(a.list))
	mux.Handle("GET /v1/projects/{project}/issues/{issue}", a.api(a.get))
	mux.Handle("PATCH /v1/projects/{project}/issues/{issue}/status", a.api(a.transition))
	return mux
}

type endpoint func(w http.ResponseWriter, r *http.Request, user string)

// api applies what every public route needs: request ID, load shedding,
// authentication, a deadline and an access log.
func (a *adapter) api(next endpoint) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		id := newRequestID()
		rec := &recorder{ResponseWriter: w, status: http.StatusOK}
		rec.Header().Set("X-Request-ID", id)
		rec.Header().Set("Cache-Control", "no-store")
		user := ""
		defer func() {
			slog.Info("request", "id", id, "method", r.Method, "route", r.Pattern,
				"status", rec.status, "user", user, "ms", time.Since(start).Milliseconds())
		}()

		select {
		case a.slots <- struct{}{}:
			defer func() { <-a.slots }()
		default:
			rec.Header().Set("Retry-After", "1")
			writeError(rec, http.StatusServiceUnavailable, "overloaded", "server is busy")
			return
		}

		token, found := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
		subject, err := verifyToken(token, a.cfg.JWTSecret, time.Now())
		if !found || err != nil {
			rec.Header().Set("WWW-Authenticate", "Bearer")
			writeError(rec, http.StatusUnauthorized, "unauthorized", errUnauthorized.Error())
			return
		}
		user = subject

		ctx, cancel := context.WithTimeout(r.Context(), a.cfg.Timeout)
		defer cancel()
		ctx = context.WithValue(ctx, requestIDKey{}, id)
		next(rec, r.WithContext(ctx), user)
	})
}

func (a *adapter) create(w http.ResponseWriter, r *http.Request, user string) {
	keys := r.Header.Values("Idempotency-Key")
	if len(keys) != 1 || keys[0] == "" || len(keys[0]) > 255 {
		writeError(w, http.StatusBadRequest, "invalid_request", "exactly one Idempotency-Key of 1-255 characters is required")
		return
	}
	body, ok := readJSON(w, r)
	if ok {
		a.forward(w, r, user, body, http.Header{"Idempotency-Key": {keys[0]}})
	}
}

func (a *adapter) list(w http.ResponseWriter, r *http.Request, user string) {
	a.forward(w, r, user, nil, nil)
}

func (a *adapter) get(w http.ResponseWriter, r *http.Request, user string) {
	a.forward(w, r, user, nil, nil)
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
		a.forward(w, r, user, body, http.Header{"X-Expected-Version": {version}})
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

// forward builds a brand-new upstream request, so client headers can never
// impersonate the identity headers. It does not retry: clients do, safely,
// with their idempotency key.
func (a *adapter) forward(w http.ResponseWriter, r *http.Request, user string, body []byte, extra http.Header) {
	segments := []string{"internal", "projects", url.PathEscape(r.PathValue("project")), "issues"}
	if issue := r.PathValue("issue"); issue != "" {
		segments = append(segments, url.PathEscape(issue))
		if r.Method == http.MethodPatch {
			segments = append(segments, "status")
		}
	}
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
	for name, values := range extra {
		req.Header[name] = values
	}
	req.Header.Set("Content-Type", "application/json")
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
	for _, name := range []string{"Content-Type", "ETag", "Idempotent-Replayed", "Retry-After"} {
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

func readJSON(w http.ResponseWriter, r *http.Request) ([]byte, bool) {
	if media, _, err := mime.ParseMediaType(r.Header.Get("Content-Type")); err != nil || media != "application/json" {
		writeError(w, http.StatusUnsupportedMediaType, "unsupported_media_type", "Content-Type must be application/json")
		return nil, false
	}
	body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, maxRequestBody))
	var tooLarge *http.MaxBytesError
	switch {
	case errors.As(err, &tooLarge):
		writeError(w, http.StatusRequestEntityTooLarge, "too_large", "body is too large")
	case err != nil || !json.Valid(body):
		writeError(w, http.StatusBadRequest, "invalid_request", "body is not valid JSON")
	default:
		return body, true
	}
	return nil, false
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
}

func (r *recorder) WriteHeader(status int) {
	r.status = status
	r.ResponseWriter.WriteHeader(status)
}
