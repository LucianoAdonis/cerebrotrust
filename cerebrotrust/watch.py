"""``cerebro watch``: the rollback trigger as a check on live metrics.

FDE method steps 12 and 13 ask for a rollback trigger that is an alert on a
live metric, not a judgment call made under pressure. ``[watch]`` in
``cerebrotrust.toml`` states the limits with the same keys as
``[expectations]``, and ``cerebro watch`` checks the production logs of the
last window against them:

    [watch]
    window = "1h"            # how far back to look: 90s, 30m, 1h, 7d
    min_rows = 30            # fewer live cases: every check is unmeasured (not failed)
    max_error_rate = 0.02
    latency_p95_s = 6.0
    cost_mean_usd = 0.02
    # webhook = "https://hooks.example.com/..."   # POSTed when a check fails

    [watch.scores]           # minimum mean of scores written by `cerebro score-logs`
    no_pii = 1.0

Run it from cron or CI after ``cerebro score-logs``. It exits 1 when a check
fails, which is the signal to roll back; it never rolls anything back itself.
With ``--strict`` an unmeasured check fails too.

Cost per case is the sum of the trace's LLM spans; a trace with an unpriced
call, or no recorded LLM call, has unknown cost, and unknown is not zero.
"""

from __future__ import annotations

import json
import re
import sys
import time
import urllib.request
from typing import Any

from . import expectations as X
from .evals import summarize_rows
from .store import Store

_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
LIMIT_KEYS = ("min_rows", "max_error_rate", "latency_p95_s", "latency_mean_s", "cost_mean_usd",
              "scores")


def parse_window(value: str | int | float) -> float:
    if isinstance(value, (int, float)):
        return float(value)
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*", str(value))
    if not m:
        raise ValueError(f"window {value!r}: use a number of seconds or e.g. 90s, 30m, 1h, 7d")
    return float(m.group(1)) * _UNITS[m.group(2) or "s"]


def live_rows(store: Store, project: str, since: float, limit: int = 20000) -> list[dict]:
    """Root log spans since ``since``, shaped like eval rows (scores, metrics, error)."""
    roots = store.root_spans(project, source="log", since=since, limit=limit)
    llm: dict[str, list[dict]] = {}
    for r in store.query("SELECT trace_id, metrics FROM spans WHERE project = ? AND "
                         "span_type = 'llm' AND created >= ?", (project, since), limit=limit * 8):
        llm.setdefault(r["trace_id"], []).append(r.get("metrics") or {})
    rows = []
    for sp in roots:
        calls = llm.get(sp["trace_id"], [])
        costs = [m.get("cost_usd") for m in calls]
        tokens = sum((m.get("prompt_tokens") or 0) + (m.get("completion_tokens") or 0) for m in calls)
        latency = (sp["end_ts"] - sp["start_ts"]) if sp.get("end_ts") and sp.get("start_ts") else None
        rows.append({
            "span_id": sp["id"], "trace_id": sp["trace_id"], "row_key": sp["id"], "trial": 0,
            "input": sp.get("input"), "output": sp.get("output"), "expected": sp.get("expected"),
            "error": sp.get("error"), "scores": sp.get("scores") or {}, "score_details": {},
            "metadata": sp.get("metadata") or {},
            "metrics": {"latency_s": latency, "llm_calls": len(calls), "tokens": tokens,
                        "cost_usd": (sum(costs) if calls and None not in costs else None)},
        })
    return rows


def check(store: Store, project: str, cfg: dict, window: str | float | None = None,
          now: float | None = None) -> dict:
    watch = dict(cfg.get("watch") or {})
    if not any(k in watch for k in LIMIT_KEYS if k != "min_rows"):
        raise ValueError("no limits in [watch]; add e.g. max_error_rate or [watch.scores]")
    seconds = parse_window(window if window is not None else watch.get("window", "1h"))
    now = now or time.time()
    rows = live_rows(store, project, now - seconds)
    summary = summarize_rows(rows) if rows else {"rows": 0, "scores": {}, "metrics": {}}
    limits = {k: watch[k] for k in LIMIT_KEYS if k in watch and k != "min_rows"}
    checks = X.evaluate(summary, limits)
    floor = int(watch.get("min_rows", 1))
    if len(rows) < floor:
        # A quiet window is not evidence of health, and not a reason to roll back either.
        why = f"only {len(rows)} live case(s) in window, need {floor}"
        checks = [{"check": "min_rows", "status": "unmeasured", "measured": len(rows),
                   "limit": floor, "detail": why}] + [
            {**c, "status": "unmeasured", "measured": None, "detail": why} for c in checks]
    elif "min_rows" in watch:
        checks = [{"check": "min_rows", "status": "pass", "measured": len(rows), "limit": floor,
                   "detail": ""}] + checks
    return {"project": project, "window_s": seconds, "since": now - seconds, "rows": len(rows),
            "checks": checks, "summary": summary}


def notify(url: str, payload: dict, timeout: float = 10) -> str | None:
    """POST the failed checks. Returns an error message instead of raising."""
    body = json.dumps(payload, default=str).encode()
    req = urllib.request.Request(url, data=body, headers={"content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return None if resp.status < 400 else f"webhook answered {resp.status}"
    except Exception as e:  # never let the alert path hide the verdict
        return f"webhook failed: {type(e).__name__}: {e}"


def run(store: Store, project: str, cfg: dict, window: Any = None, strict: bool = False,
        as_json: bool = False, out=None) -> int:
    out = out or sys.stdout
    res = check(store, project, cfg, window)
    ok = X.gate_passed(res["checks"], strict=strict)
    res["passed"] = ok
    failed = [c for c in res["checks"] if c["status"] == "fail"
              or (strict and c["status"] == "unmeasured")]
    url = (cfg.get("watch") or {}).get("webhook")
    if failed and url:
        err = notify(url, {"project": project, "window_s": res["window_s"], "rows": res["rows"],
                           "failed": failed, "action": "rollback trigger fired"})
        res["webhook"] = err or "sent"
        if err:
            print(err, file=sys.stderr)
    if as_json:
        out.write(json.dumps({k: v for k, v in res.items() if k != "summary"}, default=str) + "\n")
    else:
        out.write(f"Watch {project}, last {res['window_s']:.0f}s, {res['rows']} live case(s): "
                  f"{'OK' if ok else 'ROLLBACK TRIGGER'}\n{X.format_checks(res['checks'])}\n")
    return 0 if ok else 1
