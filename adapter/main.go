// Command adapter is the public HTTP edge of the issue service.
package main

import (
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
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

func secret(name string) (string, error) {
	v := os.Getenv(name)
	if len(v) < 32 {
		return "", fmt.Errorf("%s must be at least 32 characters", name)
	}
	return v, nil
}

func number(name string, fallback int) (int, error) {
	n, err := strconv.Atoi(env(name, strconv.Itoa(fallback)))
	if err != nil || n <= 0 {
		return 0, fmt.Errorf("%s must be a positive integer", name)
	}
	return n, nil
}

// upstreamTLS trusts an extra CA for an HTTPS service URL.
func upstreamTLS(caFile string) (*tls.Config, error) {
	config := &tls.Config{MinVersion: tls.VersionTLS12}
	if caFile == "" {
		return config, nil
	}
	pem, err := os.ReadFile(caFile)
	if err != nil {
		return nil, fmt.Errorf("cannot load UPSTREAM_CA_FILE: %w", err)
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(pem) {
		return nil, errors.New("UPSTREAM_CA_FILE holds no certificate")
	}
	config.RootCAs = pool
	return config, nil
}

// loadConfig reads and validates the environment.
func loadConfig() (Config, error) {
	upstream, err := url.Parse(env("SERVICE_URL", "http://127.0.0.1:8000"))
	if err != nil || upstream.Host == "" {
		return Config{}, errors.New("invalid SERVICE_URL")
	}
	internal, err1 := secret("INTERNAL_TOKEN")
	jwt, err2 := secret("JWT_SECRET")
	inFlight, err3 := number("MAX_IN_FLIGHT", 256)
	rps, err4 := number("RATE_LIMIT_RPS", 20)
	burst, err5 := number("RATE_LIMIT_BURST", 40)
	upstreamConfig, err6 := upstreamTLS(os.Getenv("UPSTREAM_CA_FILE"))
	return Config{
		Upstream:      upstream,
		UpstreamTLS:   upstreamConfig,
		InternalToken: internal,
		JWTSecret:     []byte(jwt),
		MaxInFlight:   inFlight,
		Timeout:       10 * time.Second,
		RatePerSecond: float64(rps),
		Burst:         burst,
		SecureCookies: os.Getenv("SECURE_COOKIES") == "true",
	}, errors.Join(err1, err2, err3, err4, err5, err6)
}

// run serves until ctx is cancelled or a listener fails, then drains.
func run(ctx context.Context) error {
	cfg, err := loadConfig()
	if err != nil {
		return err
	}
	certFile, keyFile := os.Getenv("TLS_CERT_FILE"), os.Getenv("TLS_KEY_FILE")
	if (certFile == "") != (keyFile == "") {
		return errors.New("TLS_CERT_FILE and TLS_KEY_FILE must be set together")
	}
	handlers := NewAdapter(cfg)

	// Metrics are unauthenticated, so they get their own private listener.
	metricsServer := &http.Server{
		Addr: env("METRICS_ADDR", "127.0.0.1:9090"), Handler: handlers.Metrics, ReadHeaderTimeout: 5 * time.Second,
	}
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

	failed := make(chan error, 2)
	go func() { failed <- fmt.Errorf("metrics server: %w", metricsServer.ListenAndServe()) }()
	go func() {
		slog.Info("listening", "addr", server.Addr, "tls", certFile != "")
		if certFile != "" {
			failed <- fmt.Errorf("server: %w", server.ListenAndServeTLS(certFile, keyFile))
			return
		}
		slog.Warn("TLS is off: tokens travel in clear text unless a proxy terminates TLS")
		failed <- fmt.Errorf("server: %w", server.ListenAndServe())
	}()

	select {
	case err = <-failed:
	case <-ctx.Done():
		err = nil
	}
	drain, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	return errors.Join(err, server.Shutdown(drain), metricsServer.Shutdown(drain))
}

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := run(ctx); err != nil {
		slog.Error("adapter failed", "error", err)
		os.Exit(1)
	}
}
