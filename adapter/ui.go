package main

import (
	"encoding/json"
	"mime"
	"net/http"
	"regexp"
	"strings"
	"time"
)

const sessionCookie = "issuehub_session"

var uiPath = regexp.MustCompile(`^/ui(/[A-Za-z0-9_.-]*)*$`)

// ui serves the browser side. Pages are rendered by the service; the adapter
// owns the session cookie, rate limits and security headers.
func (a *adapter) ui(w http.ResponseWriter, r *http.Request) {
	h := w.Header()
	h.Set("Content-Security-Policy",
		"default-src 'none'; style-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
	h.Set("Referrer-Policy", "no-referrer")
	h.Set("X-Content-Type-Options", "nosniff")

	// Strict allow-list, so nothing can reshape the upstream path.
	if !uiPath.MatchString(r.URL.EscapedPath()) || strings.Contains(r.URL.Path, "..") {
		writeError(w, http.StatusNotFound, "not_found", "not found")
		return
	}
	switch {
	case r.URL.Path == "/ui/login" && r.Method == http.MethodPost:
		a.login(w, r)
	case r.URL.Path == "/ui/logout" && r.Method == http.MethodPost:
		a.setSession(w, r, "", -1)
		http.Redirect(w, r, "/ui/login", http.StatusSeeOther)
	case r.URL.Path == "/ui/login" || r.URL.Path == "/ui/static/style.css":
		if a.allow(w, a.ipLimiter, clientIP(r)) {
			a.forward(w, r, uiUpstream(r), "", nil, nil)
		}
	default:
		a.page(w, r)
	}
}

func (a *adapter) page(w http.ResponseWriter, r *http.Request) {
	cookie, err := r.Cookie(sessionCookie)
	var user string
	if err == nil {
		user, err = verifyToken(cookie.Value, a.cfg.JWTSecret, time.Now())
	}
	if err != nil {
		http.Redirect(w, r, "/ui/login", http.StatusSeeOther)
		return
	}
	if !a.allow(w, a.userLimiter, user) {
		return
	}
	noteUser(w, user)

	var body []byte
	extra := http.Header{}
	if r.Method == http.MethodPost {
		var ok bool
		if body, ok = readBody(w, r, "application/x-www-form-urlencoded"); !ok {
			return
		}
		extra.Set("Content-Type", "application/x-www-form-urlencoded")
	}
	if r.URL.Path == "/ui/status" {
		stats, _ := json.Marshal(a.stats(r))
		extra.Set("X-Adapter-Stats", string(stats))
	}
	a.forward(w, r, uiUpstream(r), user, body, extra)
}

func (a *adapter) login(w http.ResponseWriter, r *http.Request) {
	if !a.allow(w, a.ipLimiter, clientIP(r)) {
		return
	}
	if media, _, err := mime.ParseMediaType(r.Header.Get("Content-Type")); err != nil ||
		media != "application/x-www-form-urlencoded" {
		writeError(w, http.StatusUnsupportedMediaType, "unsupported_media_type", "a form is required")
		return
	}
	r.Body = http.MaxBytesReader(w, r.Body, maxRequestBody)
	if err := r.ParseForm(); err != nil {
		writeError(w, http.StatusBadRequest, "invalid_request", "malformed form")
		return
	}
	token := strings.TrimSpace(r.PostForm.Get("token"))
	if _, err := verifyToken(token, a.cfg.JWTSecret, time.Now()); err != nil {
		http.Redirect(w, r, "/ui/login?failed=1", http.StatusSeeOther)
		return
	}
	a.setSession(w, r, token, 0)
	http.Redirect(w, r, "/ui/", http.StatusSeeOther)
}

// setSession stores the token where scripts cannot read it. The cookie has no
// lifetime of its own: the token's expiry is enforced on every request.
func (a *adapter) setSession(w http.ResponseWriter, r *http.Request, value string, maxAge int) {
	http.SetCookie(w, &http.Cookie{
		Name: sessionCookie, Value: value, Path: "/ui", MaxAge: maxAge,
		HttpOnly: true, Secure: r.TLS != nil || a.cfg.SecureCookies, SameSite: http.SameSiteStrictMode,
	})
}

func uiUpstream(r *http.Request) []string {
	// The path was allow-listed above. "./" keeps the trailing slash of /ui/.
	rest := strings.TrimPrefix(r.URL.Path, "/ui/")
	if rest == "" {
		rest = "./"
	}
	return []string{"internal", "ui", rest}
}

func (a *adapter) stats(r *http.Request) map[string]any {
	return map[string]any{
		"TLS":                  map[bool]string{true: "on", false: "off"}[r.TLS != nil],
		"uptime":               time.Since(a.started).Round(time.Second).String(),
		"requests in flight":   len(a.slots),
		"in-flight limit":      a.cfg.MaxInFlight,
		"rate limit (req/s)":   a.cfg.RatePerSecond,
		"rate limit burst":     a.cfg.Burst,
		"upstream is on HTTPS": a.cfg.Upstream.Scheme == "https",
		"upstream host":        a.cfg.Upstream.Host,
	}
}
