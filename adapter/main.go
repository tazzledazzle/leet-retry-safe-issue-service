// Command adapter is the public HTTP edge of the issue service.
package main

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"os/signal"
	"strconv"
	"syscall"
	"time"
)

func env(name, fallback string) string {
	if v := os.Getenv(name); v != "" {
		return v
	}
	return fallback
}

func secret(name string) string {
	v := os.Getenv(name)
	if len(v) < 32 {
		slog.Error("secret must be at least 32 characters", "name", name)
		os.Exit(1)
	}
	return v
}

func fail(message string, err error) {
	slog.Error(message, "error", err)
	os.Exit(1)
}

func number(name string, fallback int) int {
	n, err := strconv.Atoi(env(name, strconv.Itoa(fallback)))
	if err != nil || n <= 0 {
		fail(name+" must be a positive integer", err)
	}
	return n
}

// upstreamTLS trusts an extra CA for an HTTPS service URL.
func upstreamTLS(caFile string) *tls.Config {
	config := &tls.Config{MinVersion: tls.VersionTLS12}
	if caFile == "" {
		return config
	}
	pem, err := os.ReadFile(caFile)
	pool := x509.NewCertPool()
	if err != nil || !pool.AppendCertsFromPEM(pem) {
		fail("cannot load UPSTREAM_CA_FILE", err)
	}
	config.RootCAs = pool
	return config
}

func main() {
	upstream, err := url.Parse(env("SERVICE_URL", "http://127.0.0.1:8000"))
	if err != nil || upstream.Host == "" {
		slog.Error("invalid SERVICE_URL")
		os.Exit(1)
	}
	certFile, keyFile := os.Getenv("TLS_CERT_FILE"), os.Getenv("TLS_KEY_FILE")
	if (certFile == "") != (keyFile == "") {
		fail("TLS_CERT_FILE and TLS_KEY_FILE must be set together", nil)
	}
	handlers := NewAdapter(Config{
		Upstream:      upstream,
		UpstreamTLS:   upstreamTLS(os.Getenv("UPSTREAM_CA_FILE")),
		InternalToken: secret("INTERNAL_TOKEN"),
		JWTSecret:     []byte(secret("JWT_SECRET")),
		MaxInFlight:   number("MAX_IN_FLIGHT", 256),
		Timeout:       10 * time.Second,
		RatePerSecond: float64(number("RATE_LIMIT_RPS", 20)),
		Burst:         number("RATE_LIMIT_BURST", 40),
		SecureCookies: os.Getenv("SECURE_COOKIES") == "true",
	})

	// Metrics are unauthenticated, so they get their own private listener.
	metricsServer := &http.Server{
		Addr: env("METRICS_ADDR", "127.0.0.1:9090"), Handler: handlers.Metrics, ReadHeaderTimeout: 5 * time.Second,
	}
	go func() {
		if err := metricsServer.ListenAndServe(); !errors.Is(err, http.ErrServerClosed) {
			fail("metrics server failed", err)
		}
	}()

	server := &http.Server{
		Addr:              env("LISTEN_ADDR", ":8080"),
		Handler:           handlers.Public,
		TLSConfig:         &tls.Config{MinVersion: tls.VersionTLS12},
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       15 * time.Second,
		WriteTimeout:      20 * time.Second,
		IdleTimeout:       60 * time.Second,
		MaxHeaderBytes:    16 << 10,
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	done := make(chan struct{})
	go func() {
		defer close(done)
		<-ctx.Done()
		drain, cancel := context.WithTimeout(context.Background(), 15*time.Second)
		defer cancel()
		_ = server.Shutdown(drain)
		_ = metricsServer.Shutdown(drain)
	}()

	slog.Info("listening", "addr", server.Addr, "tls", certFile != "")
	if certFile != "" {
		err = server.ListenAndServeTLS(certFile, keyFile)
	} else {
		slog.Warn("TLS is off: tokens travel in clear text unless a proxy terminates TLS")
		err = server.ListenAndServe()
	}
	if !errors.Is(err, http.ErrServerClosed) {
		fail("server failed", err)
	}
	<-done
}
