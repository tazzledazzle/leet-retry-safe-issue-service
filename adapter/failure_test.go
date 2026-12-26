package main

import (
	"crypto"
	"crypto/x509"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"strings"
	"testing"
	"time"
)

func marshalKey(key crypto.PrivateKey) ([]byte, error) { return x509.MarshalPKCS8PrivateKey(key) }

func testAdapter(t *testing.T, upstream string, change func(*Config)) Adapter {
	t.Helper()
	target, err := url.Parse(upstream)
	if err != nil {
		t.Fatal(err)
	}
	cfg := Config{Upstream: target, InternalToken: "internal", JWTSecret: testSecret,
		MaxInFlight: 4, Timeout: time.Second, RatePerSecond: 1000, Burst: 1000}
	if change != nil {
		change(&cfg)
	}
	return NewAdapter(cfg)
}

func send(h http.Handler, method, path, body string, headers map[string]string) *httptest.ResponseRecorder {
	req := httptest.NewRequest(method, path, strings.NewReader(body))
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, req)
	return rec
}

func bearer() map[string]string {
	return map[string]string{"Authorization": "Bearer " + sign("HS256", "alice", time.Now().Add(time.Minute))}
}

const issuesPath = "/v1/projects/demo/issues"

func TestUpstreamFailures(t *testing.T) {
	for name, c := range map[string]struct {
		handler http.HandlerFunc
		want    int
	}{
		"slow": {func(_ http.ResponseWriter, r *http.Request) {
			select {
			case <-r.Context().Done():
			case <-time.After(time.Second):
			}
		}, 504},
		"oversized": {func(w http.ResponseWriter, _ *http.Request) {
			_, _ = w.Write(make([]byte, maxResponseBody+1))
		}, 502},
		"truncated": {func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Length", "100")
			_, _ = w.Write([]byte("short"))
		}, 502},
	} {
		t.Run(name, func(t *testing.T) {
			server := httptest.NewServer(c.handler)
			defer server.Close()
			a := testAdapter(t, server.URL, func(cfg *Config) { cfg.Timeout = 200 * time.Millisecond })
			rec := send(a.Public, "GET", issuesPath, "", bearer())
			if rec.Code != c.want || rec.Header().Get("Retry-After") == "" {
				t.Fatalf("got %d %s", rec.Code, rec.Body)
			}
		})
	}
}

func TestUnreachableService(t *testing.T) {
	server := httptest.NewServer(http.NotFoundHandler())
	server.Close()
	a := testAdapter(t, server.URL, nil)
	if rec := send(a.Public, "GET", issuesPath, "", bearer()); rec.Code != 502 {
		t.Fatalf("api: %d", rec.Code)
	}
	if rec := send(a.Public, "GET", "/readyz", "", nil); rec.Code != 503 {
		t.Fatalf("readyz: %d", rec.Code)
	}
	if rec := send(a.Public, "GET", "/healthz", "", nil); rec.Code != 200 {
		t.Fatalf("liveness must not depend on the service: %d", rec.Code)
	}
}

func TestReadinessFollowsTheService(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {}))
	defer server.Close()
	if rec := send(testAdapter(t, server.URL, nil).Public, "GET", "/readyz", "", nil); rec.Code != 200 {
		t.Fatalf("readyz: %d", rec.Code)
	}
}

func TestLoadShedding(t *testing.T) {
	entered, release := make(chan struct{}), make(chan struct{})
	server := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		entered <- struct{}{}
		<-release
	}))
	defer server.Close()
	a := testAdapter(t, server.URL, func(cfg *Config) { cfg.MaxInFlight = 1 })
	done := make(chan struct{})
	go func() {
		defer close(done)
		send(a.Public, "GET", issuesPath, "", bearer())
	}()
	<-entered
	rec := send(a.Public, "GET", issuesPath, "", bearer())
	close(release)
	<-done
	if rec.Code != 503 || rec.Header().Get("Retry-After") == "" {
		t.Fatalf("got %d", rec.Code)
	}
}

func TestBrowserRoutes(t *testing.T) {
	var seen *http.Request
	server := httptest.NewServer(http.HandlerFunc(func(_ http.ResponseWriter, r *http.Request) { seen = r }))
	defer server.Close()
	a := testAdapter(t, server.URL, nil)
	session := sessionCookie + "=" + sign("HS256", "alice", time.Now().Add(time.Minute))
	form := "application/x-www-form-urlencoded"

	for _, c := range []struct{ method, path, body, contentType, upstream string }{
		{"GET", "/ui/", "", "", "/internal/ui/"},
		{"GET", "/ui/status", "", "", "/internal/ui/status"},
		{"GET", "/ui/login", "", "", "/internal/ui/login"},
		{"GET", "/ui/static/style.css", "", "", "/internal/ui/static/style.css"},
		{"POST", "/ui/projects/demo/issues", "title=x", form, "/internal/ui/projects/demo/issues"},
	} {
		seen = nil
		rec := send(a.Public, c.method, c.path, c.body, map[string]string{"Cookie": session, "Content-Type": c.contentType})
		if rec.Code != 200 || seen == nil || seen.URL.Path != c.upstream {
			t.Fatalf("%s %s: %d %v", c.method, c.path, rec.Code, seen)
		}
		if c.path == "/ui/status" && !strings.Contains(seen.Header.Get("X-Adapter-Stats"), `"TLS":"off"`) {
			t.Fatal("status page is missing adapter stats")
		}
	}

	for _, c := range []struct {
		name, method, path, body, contentType string
		want                                  int
	}{
		{"logout", "POST", "/ui/logout", "", form, 303},
		{"wrong form type", "POST", "/ui/projects/demo/issues", "{}", "application/json", 415},
		{"wrong login type", "POST", "/ui/login", "{}", "application/json", 415},
		{"malformed login", "POST", "/ui/login", "token=%zz", form, 400},
		{"bad token", "POST", "/ui/login", "token=nope", form, 303},
		{"odd path", "GET", "/ui/a%20b", "", "", 404},
		{"oversized form", "POST", "/ui/projects/demo/issues", strings.Repeat("a", maxRequestBody+1), form, 413},
	} {
		seen = nil
		rec := send(a.Public, c.method, c.path, c.body, map[string]string{"Cookie": session, "Content-Type": c.contentType})
		if rec.Code != c.want || seen != nil {
			t.Errorf("%s: got %d want %d", c.name, rec.Code, c.want)
		}
	}
}

func TestLimiterForgetsIdleClientsAndStaysBounded(t *testing.T) {
	l := newLimiter(1, 1)
	now := time.Now()
	l.allow("old", now)
	l.allow("new", now.Add(bucketIdle+time.Minute))
	if _, ok := l.buckets["old"]; ok || len(l.buckets) != 1 {
		t.Fatalf("idle bucket kept: %d", len(l.buckets))
	}
	for i := len(l.buckets); i < maxBuckets; i++ {
		l.buckets[strconv.Itoa(i)] = &bucket{used: now.Add(bucketIdle + time.Minute)}
	}
	if l.allow("one too many", now.Add(bucketIdle+time.Minute)) {
		t.Fatal("table grew past its limit")
	}
}
