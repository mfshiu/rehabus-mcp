"""Audit log and metrics for every tool call.

The audit log records who called which tool, the ids involved, the outcome and the reason codes,
one JSON object per line. It never records names, addresses or free text, so it can be kept
longer than the bookings themselves.
"""

from __future__ import annotations

import json
import sys
import threading
from collections import Counter, defaultdict, deque
from datetime import datetime
from pathlib import Path
from typing import Any

from .domain import TAIPEI

ID_FIELDS = ("passenger_id", "draft_id", "booking_id")


class Metrics:
    def __init__(self, keep: int = 2000) -> None:
        self.calls: Counter[tuple[str, str]] = Counter()
        self.reasons: Counter[str] = Counter()
        self._latency: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=keep))
        self._lock = threading.Lock()

    def record(self, tool: str, outcome: str, ms: float, reasons: list[str]) -> None:
        with self._lock:
            self.calls[(tool, outcome)] += 1
            self.reasons.update(reasons)
            self._latency[tool].append(ms)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            tools: dict[str, Any] = {}
            for (tool, outcome), count in sorted(self.calls.items()):
                tools.setdefault(tool, {"outcomes": {}})["outcomes"][outcome] = count
            for tool, samples in self._latency.items():
                ordered = sorted(samples)
                tools.setdefault(tool, {"outcomes": {}})["latency_ms"] = {
                    "p50": round(_percentile(ordered, 0.50), 2),
                    "p95": round(_percentile(ordered, 0.95), 2),
                }
            return {"tools": tools, "refusal_reasons": dict(sorted(self.reasons.items()))}

    def prometheus(self) -> str:
        lines = ["# TYPE rehabus_tool_calls_total counter"]
        with self._lock:
            for (tool, outcome), count in sorted(self.calls.items()):
                lines.append(f'rehabus_tool_calls_total{{tool="{tool}",outcome="{outcome}"}} {count}')
            lines.append("# TYPE rehabus_refusals_total counter")
            for reason, count in sorted(self.reasons.items()):
                lines.append(f'rehabus_refusals_total{{reason="{reason}"}} {count}')
        return "\n".join(lines) + "\n"


class AuditLog:
    """JSON lines to a file, to stderr ('-'), or nowhere; the last records stay in memory.

    stderr rather than stdout, because stdout carries the protocol on the stdio transport.
    """

    def __init__(self, path: str | None = None, keep: int = 500) -> None:
        self.path = path
        self.recent: deque[dict[str, Any]] = deque(maxlen=keep)
        self._lock = threading.Lock()

    def write(self, record: dict[str, Any]) -> None:
        record = {"ts": datetime.now(TAIPEI).isoformat(timespec="milliseconds"), **record}
        line = json.dumps(record, ensure_ascii=False, sort_keys=True)
        with self._lock:
            self.recent.append(record)
            if self.path == "-":
                print(line, file=sys.stderr, flush=True)
            elif self.path:
                with Path(self.path).open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")


def outcome_of(result: Any) -> tuple[str, list[str]]:
    """The outcome and reason codes of a tools/call result, as the wire carries it."""
    if not isinstance(result, dict):
        return "unknown", []
    if result.get("isError"):
        text = " ".join(part.get("text", "") for part in result.get("content", []) if isinstance(part, dict))
        if "Permission denied" in text:
            return "denied", ["permission_denied"]
        if "Rate limited" in text:
            return "rate_limited", ["rate_limited"]
        return "error", []
    structured = result.get("structuredContent") or {}
    status = structured.get("status", "ok") if isinstance(structured, dict) else "ok"
    reasons = [m.get("code") for m in structured.get("mismatches", []) if isinstance(m, dict)] \
        if isinstance(structured, dict) else []
    return status, [r for r in reasons if r]


def ids_in(arguments: dict[str, Any] | None) -> dict[str, str]:
    return {k: str(arguments[k]) for k in ID_FIELDS if arguments and arguments.get(k)}


def _percentile(ordered: list[float], share: float) -> float:
    if not ordered:
        return 0.0
    index = min(len(ordered) - 1, round(share * (len(ordered) - 1)))
    return ordered[index]
