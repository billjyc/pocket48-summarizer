"""Low-cardinality in-process HTTP metrics for the ops monitor.

No paths, query strings, headers, tokens, user data or provider payloads are
recorded. The monitor polls ``GET /metrics`` with a shared token and computes
windowed error/latency signals from the cumulative counters.
"""

from __future__ import annotations

import threading
import time
from typing import Callable

LATENCY_BUCKETS_MS = (50, 100, 250, 500, 1000, 2000, 5000)


class RequestMetrics:
    def __init__(self, wall_clock_ms: Callable[[], int] | None = None) -> None:
        self._lock = threading.Lock()
        self._wall_clock_ms = wall_clock_ms or (
            lambda: time.time_ns() // 1_000_000
        )
        self.started_at_ms = self._wall_clock_ms()
        self.requests_total = 0
        self.status_classes = {
            "2xx": 0,
            "3xx": 0,
            "4xx": 0,
            "5xx": 0,
            "other": 0,
        }
        self.duration_sum_ms = 0.0
        self.latency_buckets = [0] * (len(LATENCY_BUCKETS_MS) + 1)

    @staticmethod
    def classify_status(status_code: int) -> str:
        if 200 <= status_code < 300:
            return "2xx"
        if 300 <= status_code < 400:
            return "3xx"
        if 400 <= status_code < 500:
            return "4xx"
        if 500 <= status_code < 600:
            return "5xx"
        return "other"

    def observe(self, status_code: int, duration_ms: float) -> None:
        duration = max(0.0, float(duration_ms))
        with self._lock:
            self.requests_total += 1
            self.status_classes[self.classify_status(status_code)] += 1
            self.duration_sum_ms += duration
            for index, upper_bound in enumerate(LATENCY_BUCKETS_MS):
                if duration <= upper_bound:
                    self.latency_buckets[index] += 1
                    break
            else:
                self.latency_buckets[-1] += 1

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "started_at_ms": self.started_at_ms,
                "uptime_ms": max(
                    0, self._wall_clock_ms() - self.started_at_ms
                ),
                "requests_total": self.requests_total,
                "status_classes": dict(self.status_classes),
                "duration_sum_ms": round(self.duration_sum_ms, 3),
                "latency_buckets": {
                    str(upper_bound): self.latency_buckets[index]
                    for index, upper_bound in enumerate(LATENCY_BUCKETS_MS)
                }
                | {"+Inf": self.latency_buckets[-1]},
            }


class RequestMetricsMiddleware:
    """Pure ASGI middleware so streaming and non-HTTP scopes pass through."""

    def __init__(self, app, metrics: RequestMetrics) -> None:
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http" or scope.get("path") == "/metrics":
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()
        status_code = 0

        async def send_wrapper(message) -> None:
            nonlocal status_code
            if message.get("type") == "http.response.start":
                status_code = int(message.get("status", 0))
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        except BaseException:
            if status_code == 0:
                status_code = 500
            raise
        finally:
            self.metrics.observe(
                status_code,
                (time.perf_counter() - started) * 1000.0,
            )
