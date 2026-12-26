package main

import (
	"net/http"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/collectors"
	"github.com/prometheus/client_golang/prometheus/promhttp"
)

type metrics struct {
	registry *prometheus.Registry
	requests *prometheus.CounterVec
	duration *prometheus.HistogramVec
	limited  prometheus.Counter
	shed     prometheus.Counter
}

func newMetrics(inFlight func() float64) *metrics {
	m := &metrics{
		registry: prometheus.NewRegistry(),
		requests: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "adapter_requests_total", Help: "Requests handled",
		}, []string{"route", "status"}),
		duration: prometheus.NewHistogramVec(prometheus.HistogramOpts{
			Name: "adapter_request_duration_seconds", Help: "Request duration",
		}, []string{"route"}),
		limited: prometheus.NewCounter(prometheus.CounterOpts{
			Name: "adapter_rate_limited_total", Help: "Requests refused by rate limiting",
		}),
		shed: prometheus.NewCounter(prometheus.CounterOpts{
			Name: "adapter_shed_total", Help: "Requests refused because the adapter was full",
		}),
	}
	m.registry.MustRegister(m.requests, m.duration, m.limited, m.shed,
		prometheus.NewGaugeFunc(prometheus.GaugeOpts{Name: "adapter_in_flight", Help: "Requests in progress"}, inFlight),
		collectors.NewGoCollector())
	return m
}

func (m *metrics) handler() http.Handler {
	return promhttp.HandlerFor(m.registry, promhttp.HandlerOpts{})
}
