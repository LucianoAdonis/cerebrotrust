"""Expectations: the written agreement about what "good enough" means.

An FDE and a customer agree on numbers before arguing about outputs. Those
numbers live in ``cerebrotrust.toml`` next to the code, are reviewed like code,
and are checked by ``cerebro gate`` in CI:

    [expectations]
    min_rows = 20            # an eval on 3 rows proves nothing
    max_error_rate = 0.0
    latency_p95_s = 4.0
    cost_mean_usd = 0.01

    [expectations.scores]    # minimum mean per score
    must_include = 0.85
    no_pii = 1.0

    [expectations.regressions]   # against the experiment's baseline
    max_score_drop = 0.03        # no score mean may fall more than 3 points
    max_regressed_rows = 2       # per score

Every check reports what it measured. A check that cannot be measured (no
cost data, no baseline) is reported as ``unmeasured``, not passed.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    tomllib = None  # type: ignore

from . import pricing

CONFIG_NAMES = ("cerebrotrust.toml", ".cerebrotrust.toml")


def find_config(start: str | Path | None = None) -> Path | None:
    here = Path(start or Path.cwd()).resolve()
    for d in [here, *here.parents]:
        for name in CONFIG_NAMES:
            if (d / name).is_file():
                return d / name
    return None


def load_config(path: str | Path | None = None) -> dict:
    p = Path(path) if path else find_config()
    if p is None:
        return {}
    if p.suffix == ".json":
        cfg = json.loads(p.read_text(encoding="utf-8"))
    else:
        if tomllib is None:
            raise RuntimeError("reading TOML needs Python 3.11+")
        cfg = tomllib.loads(p.read_text(encoding="utf-8"))
    pricing.load_prices(cfg.get("pricing", {}))
    cfg["_path"] = str(p)
    return cfg


def _check(name: str, measured: Any, limit: Any, ok: bool | None, detail: str = "") -> dict:
    status = "unmeasured" if ok is None else ("pass" if ok else "fail")
    return {"check": name, "status": status, "measured": measured, "limit": limit, "detail": detail}


def evaluate(summary: dict, expectations: dict) -> list[dict]:
    """Check an experiment summary (as stored) against expectations."""
    out: list[dict] = []
    exp = expectations or {}
    m = summary.get("metrics", {})
    if "min_rows" in exp:
        out.append(_check("min_rows", summary.get("rows"), exp["min_rows"],
                          summary.get("rows", 0) >= exp["min_rows"]))
    if "max_error_rate" in exp:
        rate = summary.get("error_rate", 0.0)
        out.append(_check("max_error_rate", rate, exp["max_error_rate"],
                          rate <= exp["max_error_rate"] + 1e-12))
    for key, metric in (("latency_p95_s", "latency_p95_s"), ("latency_mean_s", "latency_mean_s"),
                        ("cost_mean_usd", "cost_mean_usd")):
        if key in exp:
            v = m.get(metric)
            out.append(_check(key, v, exp[key], None if v is None else v <= exp[key],
                              "no data" if v is None else ""))
    for name, minimum in (exp.get("scores") or {}).items():
        s = (summary.get("scores") or {}).get(name)
        mean = s.get("mean") if s else None
        out.append(_check(f"score:{name}", mean, minimum,
                          None if mean is None else mean >= minimum - 1e-12,
                          "score not produced by this eval" if s is None else
                          (f"scored on {s.get('n')} of {summary.get('rows')} rows"
                           if s.get("n") is not None and summary.get("rows")
                           and s.get("n") < summary.get("rows") else "")))
    reg = exp.get("regressions") or {}
    comp = summary.get("comparison")
    if reg:
        if not comp:
            out.append(_check("regressions", None, reg, None, "no baseline experiment"))
        else:
            for name, c in comp["scores"].items():
                if "max_score_drop" in reg and c.get("diff") is not None:
                    out.append(_check(f"drop:{name}", round(-c["diff"], 6), reg["max_score_drop"],
                                      -c["diff"] <= reg["max_score_drop"] + 1e-12,
                                      f"vs {comp['base']['name']}"))
                if "max_regressed_rows" in reg:
                    out.append(_check(f"regressed_rows:{name}", c["regressions"],
                                      reg["max_regressed_rows"],
                                      c["regressions"] <= reg["max_regressed_rows"],
                                      f"vs {comp['base']['name']}"))
    return out


def gate_passed(checks: list[dict], strict: bool = False) -> bool:
    """Fails on any failed check; with ``strict`` an unmeasured check also fails."""
    bad = {"fail", "unmeasured"} if strict else {"fail"}
    return not any(c["status"] in bad for c in checks)


def format_checks(checks: list[dict]) -> str:
    icon = {"pass": "PASS", "fail": "FAIL", "unmeasured": "----"}
    lines = []
    for c in checks:
        measured = c["measured"]
        if isinstance(measured, float):
            measured = f"{measured:.4g}"
        lines.append(f"  [{icon[c['status']]}] {c['check']:<34} measured={measured} "
                     f"limit={c['limit']} {c['detail']}".rstrip())
    return "\n".join(lines)
