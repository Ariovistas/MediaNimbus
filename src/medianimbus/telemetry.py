"""Telemetry, evidence and audit (MN-C016).

* Structured JSON log lines that carry a ``trace_id`` and pass through
  :func:`redact`, which removes bearer tokens, playback grants, signed tokens,
  API keys and anything the caller marks as private (file names, transcript text).
* An audit trail (``audit`` table) of who did what to which job, with the result
  and a deny reason, never the credential itself.
* An in-process metrics registry rendered in Prometheus text format at ``/metrics``.
"""

from __future__ import annotations

import contextvars
import json
import re
import secrets
import sys
import threading
import time
from collections import defaultdict, deque
from collections.abc import Iterable

trace_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("trace_id", default=None)

_PATTERNS = [
    (re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"), "Bearer [REDACTED]"),
    (re.compile(r"\bey[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "[REDACTED_JWT]"),
    (re.compile(r"\bmn_[A-Za-z0-9_-]{12,}"), "[REDACTED_TOKEN]"),
    (re.compile(r"/play/[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"), "/play/[REDACTED_GRANT]"),
    (re.compile(r"(?i)\b(sk|pk|rk)-[A-Za-z0-9_-]{8,}"), "[REDACTED_KEY]"),
    (re.compile(r"(?i)(api[_-]?key|secret|password|token)(\s*[=:]\s*)[^\s,;\"']+"), r"\1\2[REDACTED]"),
    (re.compile(r"(?i)X-Amz-(Signature|Credential|Security-Token)=[^&\s]+"), r"X-Amz-\1=[REDACTED]"),
]


def redact(text: str, private: Iterable[str] = ()) -> str:
    out = str(text)
    for pat, repl in _PATTERNS:
        out = pat.sub(repl, out)
    for p in private:
        if p and len(p) >= 3:
            out = out.replace(p, "[PRIVATE]")
    return out


def new_trace_id() -> str:
    return secrets.token_hex(8)


def current_trace() -> str:
    t = trace_var.get()
    return t or new_trace_id()


class JsonLog:
    """Minimal structured logger. One JSON object per line; everything is redacted."""

    def __init__(self, stream=None, enabled: bool = True):
        self.stream = stream or sys.stderr
        self.enabled = enabled
        self._lock = threading.Lock()

    def emit(self, event: str, *, level: str = "info", private: Iterable[str] = (), **fields) -> dict:
        rec = {"ts": round(time.time(), 3), "level": level, "event": event, "trace_id": trace_var.get()}
        rec.update(fields)
        line = redact(json.dumps(rec, default=str, sort_keys=True), private)
        if self.enabled:
            with self._lock:
                self.stream.write(line + "\n")
        return json.loads(line)


class Metrics:
    """Counters, gauges and a bounded latency window, rendered as Prometheus text."""

    def __init__(self, window: int = 2048):
        self._lock = threading.Lock()
        self.counters: dict[tuple[str, tuple], float] = defaultdict(float)
        self.latency: dict[str, deque] = defaultdict(lambda: deque(maxlen=window))

    def inc(self, name: str, value: float = 1.0, **labels) -> None:
        with self._lock:
            self.counters[(name, tuple(sorted(labels.items())))] += value

    def observe(self, route: str, seconds: float) -> None:
        with self._lock:
            self.latency[route].append(seconds)

    def percentiles(self, route: str) -> dict:
        with self._lock:
            xs = sorted(self.latency.get(route, ()))
        if not xs:
            return {"count": 0}

        def q(p: float) -> float:
            return xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))]

        return {"count": len(xs), "p50": q(0.5), "p95": q(0.95), "max": xs[-1]}

    def render(self, gauges: dict[str, float | dict] | None = None) -> str:
        lines: list[str] = []
        with self._lock:
            items = sorted(self.counters.items())
            routes = sorted(self.latency)
        seen: set[str] = set()
        for (name, labels), v in items:
            if name not in seen:
                lines.append(f"# TYPE {name} counter")
                seen.add(name)
            lab = ",".join(f'{k}="{_esc(val)}"' for k, val in labels)
            lines.append(f"{name}{{{lab}}} {v:g}" if lab else f"{name} {v:g}")
        for name, val in sorted((gauges or {}).items()):
            lines.append(f"# TYPE {name} gauge")
            if isinstance(val, dict):
                for lab, v in sorted(val.items()):
                    k, _, lv = lab.partition("=")
                    lines.append(f'{name}{{{k}="{_esc(lv)}"}} {float(v):g}')
            else:
                lines.append(f"{name} {float(val):g}")
        if routes:
            lines.append("# TYPE medianimbus_http_request_seconds summary")
            for r in routes:
                p = self.percentiles(r)
                for qn, key in (("0.5", "p50"), ("0.95", "p95")):
                    lines.append(f'medianimbus_http_request_seconds{{route="{_esc(r)}",quantile="{qn}"}} {p[key]:.6f}')
                lines.append(f'medianimbus_http_request_seconds_count{{route="{_esc(r)}"}} {p["count"]}')
        return "\n".join(lines) + "\n"


def _esc(v: object) -> str:
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
