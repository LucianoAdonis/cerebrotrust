"""``cerebro sessions``: requests grouped by conversation or by user.

Multi-turn failures (the bot forgets what was said, loops on the same
question, a user gives up after three tries) only show per conversation. A
request's session and user come from ``metadata.session_id`` / ``user_id``,
which the importers fill from OpenTelemetry (``session.id``,
``gen_ai.conversation.id``, ``user.id``, ``enduser.id``), Datadog
(``session_id``, ``user_id`` tags), the proxy (``x-session-id`` and
``x-user-id`` request headers) and ``ct.start_span(metadata=...)``.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from .store import Store


def _failing(span: dict, threshold: float) -> list[str]:
    out = [n for n, v in (span.get("scores") or {}).items() if v is not None and v < threshold]
    if span.get("error"):
        out.append("error")
    return out


def group(spans: list[dict], by: str = "session", threshold: float = 0.75) -> list[dict]:
    key = "session_id" if by == "session" else "user_id"
    groups: dict[str, list[dict]] = defaultdict(list)
    for s in spans:
        k = (s.get("metadata") or {}).get(key)
        if k is not None:
            groups[str(k)].append(s)
    out = []
    for k, members in groups.items():
        members.sort(key=lambda s: s.get("start_ts") or s.get("created") or 0)
        fails = [(i, _failing(s, threshold)) for i, s in enumerate(members)]
        costs = [(s.get("metrics") or {}).get("cost_usd") for s in members]
        calls = [(s.get("metrics") or {}).get("llm_calls") for s in members]
        first_fail = next((i for i, f in fails if f), None)
        out.append({
            by: k, "requests": len(members),
            "first": members[0].get("start_ts") or members[0].get("created"),
            "last": members[-1].get("start_ts") or members[-1].get("created"),
            "errors": sum(1 for s in members if s.get("error")),
            "failing_requests": sum(1 for _, f in fails if f),
            "failing_checks": sorted({n for _, f in fails for n in f}),
            "first_failure_at_turn": None if first_fail is None else first_fail + 1,
            "ended_on_failure": bool(fails[-1][1]),
            "model_calls": None if any(c is None for c in calls) else sum(calls),
            "cost_usd": None if any(c is None for c in costs) else round(sum(costs), 6),
            "users": sorted({str((s.get("metadata") or {}).get("user_id"))
                             for s in members if (s.get("metadata") or {}).get("user_id")})
            if by == "session" else None,
            "trace_ids": [s.get("trace_id") for s in members][:50],
        })
    out.sort(key=lambda g: (-g["failing_requests"], -g["requests"]))
    return out


def run(store: Store, project: str, by: str = "session", limit: int = 5000,
        since: float | None = None) -> dict[str, Any]:
    roots = store.root_spans(project, source="log", limit=limit, since=since)
    groups = group(roots, by)
    keyed = sum(g["requests"] for g in groups)
    return {"by": by, "groups": groups, "requests_read": len(roots),
            "requests_without_" + by: len(roots) - keyed}
