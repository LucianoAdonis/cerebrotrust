"""``cerebro annotate``: a customer expert labels cases in a spreadsheet; scorers are checked against them.

LLM judges and code scorers need calibrating against someone who knows the
domain. That person rarely gets an account on anything, but they open
spreadsheets. So:

1. ``export`` writes a CSV of cases (question, answer, the automatic scores) with
   a blank ``label:<check>`` column per check and a comment column. By default
   half the rows fail a check and half pass, so agreement is measured on both.
2. The expert fills ``pass`` / ``fail`` (or 1 / 0, yes / no, or a 0-1 number).
3. ``import`` stores each label as human feedback on the span (``feedback``
   table, with the reviewer's name) under ``human:<check>``, so the automatic
   score it is compared with is kept.
4. ``agreement`` compares human labels with the automatic score per check:
   agreement, Cohen's kappa and the disagreeing cases, which are the ones to
   read before trusting a judge.

Cells are written so a spreadsheet does not run them as formulas (text from the
observed app that starts with ``=``, ``+``, ``-`` or ``@`` gets a leading ``'``).
"""

from __future__ import annotations

import csv
import io
import json
import random
from pathlib import Path
from typing import Any

from .store import Store

_FORMULA = ("=", "+", "-", "@", "\t", "\r")


def _cell(value: Any, max_chars: int = 4000) -> str:
    if value is None:
        return ""
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    text = text[:max_chars]
    return "'" + text if text.startswith(_FORMULA) else text


def _question(inp: Any) -> Any:
    """The last user message, when the input is a chat request; else the input."""
    if isinstance(inp, dict) and isinstance(inp.get("messages"), list):
        users = [m for m in inp["messages"] if isinstance(m, dict) and m.get("role") == "user"]
        if users:
            c = users[-1].get("content")
            if isinstance(c, list):
                c = " ".join(str(b.get("text", "")) for b in c if isinstance(b, dict)
                             and b.get("type") == "text") or json.dumps(c, default=str)[:400]
            return c
    if isinstance(inp, dict) and "question" in inp:
        return inp["question"]
    return inp


def _answer(out: Any) -> Any:
    if isinstance(out, dict) and "text" in out:
        return out["text"] or json.dumps(out.get("tool_calls"), default=str)
    return out


def export(store: Store, project: str, out: str, checks: list[str] | None = None,
           n: int = 100, experiment: str | None = None, mix: bool = True,
           seed: int = 7, threshold: float = 0.75) -> dict:
    if experiment:
        exp = store.get_experiment(experiment, project)
        if not exp:
            raise ValueError(f"no experiment {experiment!r} in project {project!r}")
        rows = store.root_spans(source="experiment", experiment_id=exp["id"], limit=100_000)
    else:
        rows = store.root_spans(project, source="log", limit=100_000)
    # an answer a person can judge: not a blank, not a turn that only calls tools
    rows = [r for r in rows if r.get("output") is not None and not (
        isinstance(r["output"], dict) and r["output"].get("tool_calls")
        and not r["output"].get("text"))]
    checks = checks or sorted({k for r in rows for k, v in (r.get("scores") or {}).items()
                               if v is not None})
    if not checks:
        raise ValueError("no checks to label: name them with --check, or run score-logs first")
    rng = random.Random(seed)

    def fails(r: dict) -> bool:
        return any((r.get("scores") or {}).get(c) is not None
                   and r["scores"][c] < threshold for c in checks)

    if mix:
        bad = [r for r in rows if fails(r)]
        good = [r for r in rows if not fails(r)]
        rng.shuffle(bad)
        rng.shuffle(good)
        take_bad = min(len(bad), n // 2)
        picked = bad[:take_bad] + good[:n - take_bad]
        if len(picked) < n:
            picked += bad[take_bad:take_bad + n - len(picked)]
    else:
        picked = rng.sample(rows, min(n, len(rows)))
    rng.shuffle(picked)  # the expert should not see the failing ones grouped together
    header = (["span_id", "question", "answer"] + [f"auto:{c}" for c in checks]
              + [f"label:{c}" for c in checks] + ["comment"])
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for r in picked:
        sc = r.get("scores") or {}
        w.writerow([r["id"], _cell(_question(r.get("input"))), _cell(_answer(r.get("output")))]
                   + [_cell("" if sc.get(c) is None else round(sc[c], 3)) for c in checks]
                   + ["" for _ in checks] + [""])
    Path(out).write_text("﻿" + buf.getvalue(), encoding="utf-8")  # BOM: Excel reads UTF-8
    return {"out": out, "rows": len(picked), "checks": checks,
            "failing_rows": sum(1 for r in picked if fails(r))}


_TRUE = {"pass", "passed", "yes", "y", "true", "ok", "good", "1"}
_FALSE = {"fail", "failed", "no", "n", "false", "bad", "0"}


def parse_label(value: str) -> float | None:
    v = (value or "").strip().lstrip("'").lower()
    if not v:
        return None
    if v in _TRUE:
        return 1.0
    if v in _FALSE:
        return 0.0
    try:
        f = float(v)
    except ValueError:
        raise ValueError(f"cannot read label {value!r}: use pass/fail, yes/no, 1/0 or 0-1")
    if not 0 <= f <= 1:
        raise ValueError(f"label {value!r} is outside 0-1")
    return f


def import_labels(store: Store, path: str, reviewer: str) -> dict:
    text = Path(path).read_text(encoding="utf-8-sig")
    reader = csv.DictReader(io.StringIO(text))
    stored = skipped = unknown = 0
    problems = []
    for i, row in enumerate(reader, start=2):
        sid = (row.get("span_id") or "").strip()
        try:
            labels = {k[len("label:"):]: parse_label(v) for k, v in row.items()
                      if k and k.startswith("label:")}
        except ValueError as e:
            problems.append(f"line {i}: {e}")
            continue
        labels = {f"human:{k}": v for k, v in labels.items() if v is not None}
        comment = (row.get("comment") or "").strip() or None
        if not labels and not comment:
            skipped += 1
            continue
        if not store.get_span(sid):
            unknown += 1
            continue
        store.add_feedback(sid, labels or None, comment, reviewer)
        stored += 1
    return {"stored": stored, "blank_rows": skipped, "unknown_span_ids": unknown,
            "problems": problems[:20]}


def agreement(store: Store, project: str, threshold: float = 0.5) -> dict:
    """Human labels against automatic scores, per check (both read as pass at >= threshold)."""
    rows = store.query(
        "SELECT f.span_id, f.scores AS human, f.reviewer, s.scores AS auto, s.input, s.output "
        "FROM feedback f JOIN spans s ON s.id = f.span_id WHERE s.project = ? "
        "ORDER BY f.created", (project,), limit=1_000_000)
    pairs: dict[str, list[tuple[bool, bool, dict]]] = {}
    for r in rows:
        human = json.loads(r["human"]) if isinstance(r["human"], str) else (r["human"] or {})
        auto = json.loads(r["auto"]) if isinstance(r["auto"], str) else (r["auto"] or {})
        for name, hv in human.items():
            check = name[len("human:"):] if name.startswith("human:") else None
            if check is None or hv is None or auto.get(check) is None:
                continue
            pairs.setdefault(check, []).append((hv >= threshold, auto[check] >= threshold, r))
    out = {}
    for check, ps in pairs.items():
        n = len(ps)
        agree = sum(1 for h, a, _ in ps if h == a)
        h_pass = sum(1 for h, _, _ in ps if h) / n
        a_pass = sum(1 for _, a, _ in ps if a) / n
        pe = h_pass * a_pass + (1 - h_pass) * (1 - a_pass)
        po = agree / n
        kappa = None if pe >= 1 else round((po - pe) / (1 - pe), 3)
        dis = [r for h, a, r in ps if h != a]
        out[check] = {
            "labelled": n, "agreement": round(po, 3), "kappa": kappa,
            "human_pass_rate": round(h_pass, 3), "auto_pass_rate": round(a_pass, 3),
            "auto_passed_human_failed": sum(1 for h, a, _ in ps if a and not h),
            "auto_failed_human_passed": sum(1 for h, a, _ in ps if h and not a),
            "disagreements": [{"span_id": r["span_id"], "question": _question(r["input"]),
                               "answer": _answer(r["output"]), "reviewer": r["reviewer"]}
                              for r in dis[:10]],
            "note": ("fewer than 30 labels: treat agreement as indicative" if n < 30 else None),
        }
    return out
