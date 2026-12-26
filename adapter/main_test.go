package main

import (
	"context"
	"encoding/pem"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func freeAddr(t *testing.T) string {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer listener.Close()
	return listener.Addr().String()
}

func validEnv(t *testing.T) {
	t.Setenv("INTERNAL_TOKEN", strings.Repeat("i", 32))
	t.Setenv("JWT_SECRET", string(testSecret))
	for _, name := range []string{"SERVICE_URL", "TLS_CERT_FILE", "TLS_KEY_FILE", "UPSTREAM_CA_FILE",
		"MAX_IN_FLIGHT", "RATE_LIMIT_RPS", "RATE_LIMIT_BURST"} {
		t.Setenv(name, "")
	}
	t.Setenv("LISTEN_ADDR", freeAddr(t))
	t.Setenv("METRICS_ADDR", freeAddr(t))
}

// writeKeyPair stores the test server's certificate and key as PEM files.
func writeKeyPair(t *testing.T) (string, string, *http.Client) {
	t.Helper()
	server := httptest.NewTLSServer(http.NotFoundHandler())
	t.Cleanup(server.Close)
	pair := server.TLS.Certificates[0]
	key, err := marshalKey(pair.PrivateKey)
	if err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	certFile, keyFile := filepath.Join(dir, "tls.crt"), filepath.Join(dir, "tls.key")
	for path, block := range map[string]*pem.Block{
		certFile: {Type: "CERTIFICATE", Bytes: pair.Certificate[0]},
		keyFile:  {Type: "PRIVATE KEY", Bytes: key},
	} {
		if err := os.WriteFile(path, pem.EncodeToMemory(block), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	return certFile, keyFile, server.Client()
}

func TestRunServesAndShutsDown(t *testing.T) {
	certFile, keyFile, tlsClient := writeKeyPair(t)
	for name, useTLS := range map[string]bool{"plain": false, "tls": true} {
		t.Run(name, func(t *testing.T) {
			validEnv(t)
			scheme, client := "http://", http.DefaultClient
			if useTLS {
				t.Setenv("TLS_CERT_FILE", certFile)
				t.Setenv("TLS_KEY_FILE", keyFile)
				scheme, client = "https://", tlsClient
			}
			ctx, cancel := context.WithCancel(context.Background())
			done := make(chan error, 1)
			go func() { done <- run(ctx) }()

			url := scheme + os.Getenv("LISTEN_ADDR") + "/healthz"
			var res *http.Response
			var err error
			for range 100 {
				if res, err = client.Get(url); err == nil {
					break
				}
				time.Sleep(20 * time.Millisecond)
			}
			if err != nil {
				t.Fatal(err)
			}
			res.Body.Close()
			if res.StatusCode != 200 {
				t.Fatalf("health: %d", res.StatusCode)
			}
			cancel()
			if err := <-done; err != nil {
				t.Fatalf("shutdown: %v", err)
			}
		})
	}
}

func TestRunRejectsBadConfiguration(t *testing.T) {
	notPEM := filepath.Join(t.TempDir(), "ca")
	if err := os.WriteFile(notPEM, []byte("nonsense"), 0o600); err != nil {
		t.Fatal(err)
	}
	for _, c := range []struct{ name, value, want string }{
		{"INTERNAL_TOKEN", "short", "INTERNAL_TOKEN"},
		{"JWT_SECRET", "short", "JWT_SECRET"},
		{"SERVICE_URL", "not a url", "SERVICE_URL"},
		{"RATE_LIMIT_RPS", "0", "RATE_LIMIT_RPS"},
		{"MAX_IN_FLIGHT", "lots", "MAX_IN_FLIGHT"},
		{"UPSTREAM_CA_FILE", "/nonexistent", "UPSTREAM_CA_FILE"},
		{"UPSTREAM_CA_FILE", notPEM, "no certificate"},
		{"TLS_CERT_FILE", "only-one", "set together"},
		{"LISTEN_ADDR", "bad address", "server"},
		{"METRICS_ADDR", "bad address", "metrics server"},
	} {
		t.Run(c.name, func(t *testing.T) {
			validEnv(t)
			t.Setenv(c.name, c.value)
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()
			if err := run(ctx); err == nil || !strings.Contains(err.Error(), c.want) {
				t.Fatalf("got %v, want mention of %q", err, c.want)
			}
		})
	}
}

func TestUpstreamCAIsLoaded(t *testing.T) {
	certFile, _, _ := writeKeyPair(t)
	config, err := upstreamTLS(certFile)
	if err != nil || config.RootCAs == nil {
		t.Fatal(err)
	}
}
