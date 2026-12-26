"""Prometheus metrics, aggregated across gunicorn workers when configured."""

import os

from prometheus_client import (
    CONTENT_TYPE_LATEST, REGISTRY, CollectorRegistry, Counter, Histogram, generate_latest, multiprocess,
)

REQUESTS = Counter("issue_requests_total", "Requests handled", ["route", "method", "status"])
LATENCY = Histogram("issue_request_duration_seconds", "Request duration", ["route"])
REPLAYS = Counter("issue_idempotent_replays_total", "Creates answered from a saved response")
CONFLICTS = Counter("issue_version_conflicts_total", "Updates rejected as stale")

_METHODS = {"GET", "POST", "PATCH"}


def observe(route: str, method: str, status: int, seconds: float) -> None:
    # Labels are fixed sets: raw paths or methods would grow memory without bound.
    REQUESTS.labels(route, method if method in _METHODS else "other", str(status)).inc()
    LATENCY.labels(route).observe(seconds)


def render() -> tuple[bytes, str]:
    registry = REGISTRY
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
    return generate_latest(registry), CONTENT_TYPE_LATEST
