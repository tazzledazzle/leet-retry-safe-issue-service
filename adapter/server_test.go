package main

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
	"time"
)

var testSecret = []byte(strings.Repeat("j", 32))

func sign(alg, sub string, exp time.Time) string {
	enc := base64.RawURLEncoding.EncodeToString
	head := enc([]byte(fmt.Sprintf(`{"alg":%q}`, alg)))
	body := enc([]byte(fmt.Sprintf(`{"sub":%q,"iss":"issuehub","aud":"issue-api","exp":%d}`, sub, exp.Unix())))
	mac := hmac.New(sha256.New, testSecret)
	mac.Write([]byte(head + "." + body))
	return head + "." + body + "." + enc(mac.Sum(nil))
}

func TestVerifyToken(t *testing.T) {
	now := time.Now()
	if sub, err := verifyToken(sign("HS256", "alice", now.Add(time.Minute)), testSecret, now); err != nil || sub != "alice" {
		t.Fatalf("valid token rejected: %q %v", sub, err)
	}
	for name, token := range map[string]string{
		"expired":  sign("HS256", "alice", now.Add(-time.Minute)),
		"alg none": sign("none", "alice", now.Add(time.Minute)),
		"bad user": sign("HS256", "a\r\nb", now.Add(time.Minute)),
		"tampered": sign("HS256", "alice", now.Add(time.Minute)) + "x",
		"garbage":  "a.b",
	} {
		if _, err := verifyToken(token, testSecret, now); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}

func TestHandler(t *testing.T) {
	var seen *http.Request
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		seen = r
		w.Header().Set("ETag", `"2"`)
	}))
	defer upstream.Close()
	target, _ := url.Parse(upstream.URL)
	handler := NewAdapter(Config{Upstream: target, InternalToken: "internal", JWTSecret: testSecret, MaxInFlight: 4, Timeout: time.Second,
		RatePerSecond: 100, Burst: 100}).Public
	bearer := "Bearer " + sign("HS256", "alice", time.Now().Add(time.Minute))

	do := func(method, path, body string, headers map[string]string) *httptest.ResponseRecorder {
		seen = nil
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		for k, v := range headers {
			req.Header.Set(k, v)
		}
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, req)
		return rec
	}
	json := func(extra ...string) map[string]string {
		h := map[string]string{"Authorization": bearer, "Content-Type": "application/json"}
		for i := 0; i < len(extra); i += 2 {
			h[extra[i]] = extra[i+1]
		}
		return h
	}

	const issues = "/v1/projects/demo/issues"
	const status = issues + "/abc/status"
	for _, c := range []struct {
		name, method, path, body string
		headers                  map[string]string
		want                     int
	}{
		{"no token", "GET", issues, "", nil, 401},
		{"no key", "POST", issues, `{}`, json(), 400},
		{"bad json", "POST", issues, `{`, json("Idempotency-Key", "k"), 400},
		{"too large", "POST", issues, strings.Repeat(" ", maxRequestBody+1), json("Idempotency-Key", "k"), 413},
		{"wrong type", "POST", issues, `{}`, json("Idempotency-Key", "k", "Content-Type", "text/plain"), 415},
		{"no if-match", "PATCH", status, `{}`, json(), 428},
		{"weak etag", "PATCH", status, `{}`, json("If-Match", `W/"1"`), 400},
		{"traversal", "GET", issues + "/%2e%2e%2f", "", json(), 404},
	} {
		if rec := do(c.method, c.path, c.body, c.headers); rec.Code != c.want || seen != nil {
			t.Errorf("%s: got %d want %d (forwarded=%v)", c.name, rec.Code, c.want, seen != nil)
		}
	}

	rec := do("PATCH", status, `{"status":"closed"}`, json("If-Match", `"1"`, "X-User-ID", "mallory"))
	if rec.Code != 200 || rec.Header().Get("ETag") != `"2"` {
		t.Fatalf("got %d %v", rec.Code, rec.Header())
	}
	if seen.URL.Path != "/internal/projects/demo/issues/abc/status" || seen.Header.Get("X-User-ID") != "alice" ||
		seen.Header.Get("X-Expected-Version") != "1" || seen.Header.Get("X-Internal-Token") != "internal" {
		t.Fatalf("wrong upstream request: %s %v", seen.URL, seen.Header)
	}
}

func TestRateLimitAndBrowserSession(t *testing.T) {
	forwarded := 0
	upstream := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { forwarded++ }))
	defer upstream.Close()
	target, _ := url.Parse(upstream.URL)
	a := NewAdapter(Config{Upstream: target, InternalToken: "internal", JWTSecret: testSecret,
		MaxInFlight: 4, Timeout: time.Second, RatePerSecond: 0.001, Burst: 2})
	token := sign("HS256", "alice", time.Now().Add(time.Minute))

	do := func(method, path, body string, headers map[string]string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		for k, v := range headers {
			req.Header.Set(k, v)
		}
		rec := httptest.NewRecorder()
		a.Public.ServeHTTP(rec, req)
		return rec
	}
	form := "application/x-www-form-urlencoded"

	if rec := do("GET", "/ui/", "", nil); rec.Code != 303 || rec.Header().Get("Location") != "/ui/login" {
		t.Fatalf("anonymous page: %d", rec.Code)
	}
	login := do("POST", "/ui/login", url.Values{"token": {token}}.Encode(), map[string]string{"Content-Type": form})
	cookie := login.Result().Cookies()
	if login.Code != 303 || len(cookie) != 1 || !cookie[0].HttpOnly || cookie[0].SameSite != http.SameSiteStrictMode {
		t.Fatalf("login: %d %v", login.Code, cookie)
	}
	session := sessionCookie + "=" + token
	cross := do("POST", "/ui/projects/demo/issues", "title=x",
		map[string]string{"Content-Type": form, "Cookie": session, "Sec-Fetch-Site": "cross-site"})
	if cross.Code != 403 || forwarded != 0 {
		t.Fatalf("cross-site write: %d forwarded=%d", cross.Code, forwarded)
	}
	// The API must ignore cookies entirely.
	if rec := do("GET", "/v1/projects/demo/issues", "", map[string]string{"Cookie": session}); rec.Code != 401 {
		t.Fatalf("cookie on API: %d", rec.Code)
	}
	codes := []int{}
	for range 3 {
		codes = append(codes, do("GET", "/v1/projects/demo/issues", "", map[string]string{"Authorization": "Bearer " + token}).Code)
	}
	if codes[0] != 200 || codes[1] != 200 || codes[2] != 429 || forwarded != 2 {
		t.Fatalf("rate limit: %v forwarded=%d", codes, forwarded)
	}
	metrics := httptest.NewRecorder()
	a.Metrics.ServeHTTP(metrics, httptest.NewRequest("GET", "/metrics", nil))
	if !strings.Contains(metrics.Body.String(), "adapter_rate_limited_total 1") {
		t.Fatal("rate limit not counted")
	}
}
