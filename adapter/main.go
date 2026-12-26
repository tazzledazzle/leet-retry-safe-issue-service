// Command adapter is the public HTTP edge of the issue service.
package main

import (
	"context"
	"errors"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"os/signal"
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

func main() {
	upstream, err := url.Parse(env("SERVICE_URL", "http://127.0.0.1:8000"))
	if err != nil || upstream.Host == "" {
		slog.Error("invalid SERVICE_URL")
		os.Exit(1)
	}
	server := &http.Server{
		Addr: env("LISTEN_ADDR", ":8080"),
		Handler: NewHandler(Config{
			Upstream:      upstream,
			InternalToken: secret("INTERNAL_TOKEN"),
			JWTSecret:     []byte(secret("JWT_SECRET")),
			MaxInFlight:   256,
			Timeout:       10 * time.Second,
		}),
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
	}()

	slog.Info("listening", "addr", server.Addr)
	if err := server.ListenAndServe(); !errors.Is(err, http.ErrServerClosed) {
		slog.Error("server failed", "error", err)
		os.Exit(1)
	}
	<-done
}
