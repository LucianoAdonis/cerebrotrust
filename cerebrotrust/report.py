"""Automated reports: one experiment, or a comparison of two, as Markdown and HTML.

The report is written for the person who has to decide (a customer lead, an
engineering manager), so it opens with the verdict and the numbers behind it,
then shows evidence, then method. Its last section lists what the report does
not show. That section is generated from the data (sample size, judge type,
missing costs, unmeasured checks) and is never left out: a report that hides
its own weak spots is worth less than one that states them.
"""

from __future__ import annotations

import datetime as dt
import html
import json
from typing import Any

from . import expectations as X
from . import patterns as P
from .evals import SUMMARY_KEYS, compare, critical_changes
from .store import Store


def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v * 100:.1f}%"


def _num(v: Any, unit: str = "") -> str:
    if v is None:
        return "n/a"
    if isinstance(v, float):
        return f"{v:.4g}{unit}"
    return f"{v}{unit}"


def _usd(v: float | None) -> str:
    return "unknown" if v is None else f"${v:.5f}"


def _short(v: Any, n: int = 280) -> str:
    text = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, default=str)
    return text if len(text) <= n else text[: n - 1] + "…"


def build(store: Store, experiment_ref: str, base_ref: str | None = None,
          config: dict | None = None, project: str | None = None,
          max_rows: int = 6) -> dict:
    """Collect everything a report needs into one dict (also what ``--json`` prints)."""
    exp = store.get_experiment(experiment_ref, project)
    if exp is None:
        raise KeyError(f"experiment {experiment_ref!r} not found")
    base = store.get_experiment(base_ref, project) if base_ref else (
        store.get_experiment(exp["base_experiment_id"]) if exp.get("base_experiment_id") else None)
    summary = exp.get("summary") or {}
    comp = compare(store, base["id"], exp["id"]) if base else None
    if comp:
        summary = {**summary, "comparison": {k: comp[k] for k in SUMMARY_KEYS}}
    cfg = config or {}
    crit_cfg = (cfg.get("expectations") or {}).get("critical")
    critical = {"cases": (summary.get("critical") or {}).get("cases", 0),
                "failing": X.critical_errors(summary, crit_cfg),
                "scores": (crit_cfg or {}).get("scores"),
                "new_failures": [], "fixed": []}
    if comp:
        critical["new_failures"], critical["fixed"] = critical_changes(
            comp["critical"]["rows"], critical["scores"])
    checks = X.evaluate(summary, cfg.get("expectations", {})) if cfg.get("expectations") else []
    findings = P.run(store, exp["project"], experiment_id=exp["id"], save=False)

    spans = store.spans_for_experiment(exp["id"])
    judges = sorted({(s.get("metadata") or {}).get("model") for s in spans
                     if (s.get("metadata") or {}).get("role") == "judge"} - {None})
    models = sorted({(s.get("metadata") or {}).get("model") for s in spans
                     if s.get("span_type") == "llm" and (s.get("metadata") or {}).get("role") != "judge"}
                    - {None})

    notable = []
    if comp:
        ranked = sorted(comp["rows"], key=lambda r: sum(r["deltas"].values()))
        notable = ranked[: max_rows // 2] + [r for r in ranked[::-1][: max_rows // 2]
                                              if sum(r["deltas"].values()) > 0]
        notable = [r for r in notable if any(abs(d) > 1e-9 for d in r["deltas"].values())]

    gaps = []
    rows = summary.get("rows", 0)
    cases = summary.get("cases", rows)
    if cases < 30:
        gaps.append(f"Small sample: {cases} cases. Differences of a few points can be noise; "
                    "read the 95% intervals before acting on a diff.")
    if (exp.get("metadata") or {}).get("trials", 1) == 1:
        gaps.append("One trial per row: run-to-run variance of the models was not measured "
                    "(use trials=3 or more to see it).")
    if any(j.startswith("mock:") for j in judges):
        gaps.append("LLM-judge scores came from the offline mock judge (word overlap), not a "
                    "model. Treat them as a pipeline check, not as a quality measurement.")
    if any(m.startswith("mock:") for m in models):
        gaps.append("The system under test used mock models. Numbers describe the simulation, "
                    "not a real model.")
    errors = summary.get("errors") or 0
    if errors:
        gaps.append(f"{errors} of {rows} rows raised an error and were not scored. Score means "
                    f"cover only the {rows - errors} rows that ran; an error is not a pass.")
    no_calls = summary.get("rows_without_model_calls")
    if no_calls is None and rows:  # summaries stored by older versions
        no_calls = rows if not summary.get("metrics", {}).get("llm_calls_total") else 0
    if no_calls and no_calls == rows:
        gaps.append("No model call was traced in any row, so tokens and cost were not measured. "
                    "If the system under test calls a model, those calls are not instrumented "
                    "(see the cerebrotrust-instrument skill).")
    elif no_calls:
        gaps.append(f"{no_calls} of {rows} rows made no traced model call; they add nothing to "
                    "token and cost totals.")
    if summary.get("metrics", {}).get("cost_total_usd") is None:
        gaps.append("Cost is unknown: either no model call was traced, a call had no token "
                    "usage (for example a stream without a usage event), or a model has no "
                    "configured price. Unknown cost is not shown as $0.")
    split = (exp.get("metadata") or {}).get("split")
    if split == "dev":
        gaps.append("Scored on the dev split only. The held-out split was not run, so a gain "
                    "here may be tuning to these rows; confirm on split=\"holdout\" before deciding.")
    if not critical["cases"]:
        gaps.append("No case is tagged critical, so this report cannot say whether the app makes "
                    "any of the mistakes it must never make. Tag those cases \"critical\".")
    if not exp.get("dataset_id"):
        gaps.append("The data was not a versioned dataset, so this exact run cannot be "
                    "reproduced from the store alone.")
    if any(c["status"] == "unmeasured" for c in checks):
        gaps.append("Some expectations could not be measured: "
                    + ", ".join(c["check"] for c in checks if c["status"] == "unmeasured") + ".")
    if comp and (comp["only_in_base"] or comp["only_in_comparison"]):
        gaps.append(f"{comp['only_in_base']} rows exist only in the baseline and "
                    f"{comp['only_in_comparison']} only in this run; they are left out of diffs.")
    gaps += [str(n) for n in (exp.get("metadata") or {}).get("notes", [])]
    if base and (base.get("metadata") or {}).get("recorded"):
        gaps += [f"Baseline {base['name']}: {n}" for n in (base.get("metadata") or {}).get("notes", [])]
    gaps.append("Scores measure what the scorers check and nothing else. Quality aspects "
                "without a scorer (tone, brand fit, edge cases not in the dataset) are not covered.")

    return {"experiment": exp, "base": base, "summary": summary, "comparison": comp,
            "checks": checks, "gate_passed": X.gate_passed(checks) if checks else None,
            "critical": critical, "base_summary": (base or {}).get("summary") or {},
            "findings": findings, "judges": judges, "models": models, "notable_rows": notable,
            "gaps": gaps, "generated": _now_stamp()}


def _under_test(r: dict) -> str:
    md = r["experiment"].get("metadata") or {}
    if md.get("recorded"):
        return f"recorded answers from {md.get('source', 'an outside source')} (no model run)"
    return "models " + ", ".join(r["models"]) if r["models"] else "no model call recorded"


def verdict(r: dict) -> str:
    comp = r["comparison"]
    parts = []
    if comp:
        grade = comp["grade"]
        parts.append({"improvement": f"{r['experiment']['name']} is better than {comp['base']['name']} "
                                     "on the measured scores",
                      "regression": f"{r['experiment']['name']} is worse than {comp['base']['name']} "
                                    "on the measured scores",
                      "tradeoff": f"{r['experiment']['name']} trades some scores for others against "
                                  f"{comp['base']['name']}",
                      "tie": f"{r['experiment']['name']} and {comp['base']['name']} score the same"}[grade])
        moved = [c for c in comp["scores"].values() if abs(c["diff"] or 0) > 1e-9]
        if moved and not any(c.get("significant") for c in moved):
            parts[-1] += (f", though no score difference is clear of noise at "
                          f"{comp['aligned_rows']} cases (every 95% interval includes zero)")
        new = r["critical"]["new_failures"]
        if new:
            parts.append(f"it fails {len(new)} critical case(s) that {comp['base']['name']} passed")
    if r["gate_passed"] is not None:
        failed = [c["check"] for c in r["checks"] if c["status"] == "fail"]
        parts.append("it meets every agreed expectation" if r["gate_passed"] else
                     f"it misses {len(failed)} agreed expectation(s): {', '.join(failed)}")
    s = r.get("summary") or {}
    lead = ""
    if s.get("errors"):
        lead = (f"{s['errors']} of {s.get('rows')} rows failed with an error and were not scored, "
                "so the scores below describe only the rows that ran. ")
    body = (", and ".join(parts) + ".") if parts else "No baseline or expectations to judge against."
    # names are identifiers and keep their case; only a sentence that opens with "it" is capitalized
    if body.startswith("it "):
        body = "It" + body[2:]
    return lead + body


def _now_stamp() -> str:
    """Local time with its UTC offset, so a report read elsewhere is not ambiguous."""
    now = dt.datetime.now().astimezone()
    off = now.strftime("%z")
    off = f"UTC{off[:3]}:{off[3:]}" if off not in ("+0000", "-0000") else "UTC"
    name = now.tzname() or ""
    return now.strftime("%Y-%m-%d %H:%M:%S ") + off + (
        f" ({name})" if name and name != "UTC" and not name[0] in "+-" else "")


def _lat(comp: dict, which: str, v) -> str:
    """A latency cell; a recorded run's figure is a person's handle time, so say so."""
    out = _num(v, "s")
    return out + " handle time" if v is not None and comp[which].get("recorded") else out


def _lat_name(exp: dict) -> str:
    return "Handle time" if (exp.get("metadata") or {}).get("recorded") else "Latency"


# ---------------------------------------------------------------- markdown
def to_markdown(r: dict) -> str:
    exp, s, comp = r["experiment"], r["summary"], r["comparison"]
    out = [f"# Evaluation report: {exp['name']}", "",
           f"Project `{exp['project']}` · generated {r['generated']}", "",
           f"**Verdict:** {verdict(r)}", ""]
    out += ["## Scores", ""]
    if comp:
        out += [f"| Score | {comp['base']['name']} | {exp['name']} | Diff | 95% interval | Better | Worse |",
                "|---|---|---|---|---|---|---|"]
        for n, c in comp["scores"].items():
            ci = c.get("ci95")
            ci_s = f"{ci[0] * 100:+.1f} to {ci[1] * 100:+.1f} pts" if ci else "n/a"
            diff = f"{c['diff'] * 100:+.1f} pts" if c["diff"] is not None else "n/a"
            out.append(f"| {n} | {_pct(c['base'])} | {_pct(c['comparison'])} | {diff} | {ci_s} "
                       f"| {c['improvements']} | {c['regressions']} |")
    else:
        out += ["| Score | Mean | Pass rate | Rows |", "|---|---|---|---|"]
        for n, v in s.get("scores", {}).items():
            out.append(f"| {n} | {_pct(v['mean'])} | {_pct(v['pass_rate'])} | {v['n']} |")
    out += ["", "## Latency, tokens and cost", ""]
    m = s.get("metrics", {})
    if comp:
        a, b = comp["metrics"]["base"], comp["metrics"]["comparison"]
        out += [f"| Metric | {comp['base']['name']} | {exp['name']} |", "|---|---|---|",
                f"| Latency mean | {_lat(comp, 'base', a['latency_mean_s'])} | {_lat(comp, 'comparison', b['latency_mean_s'])} |",
                f"| Latency p95 | {_lat(comp, 'base', a['latency_p95_s'])} | {_lat(comp, 'comparison', b['latency_p95_s'])} |",
                f"| Tokens per row | {_num(a['tokens_mean'])} | {_num(b['tokens_mean'])} |",
                f"| Cost per row | {_usd(a['cost_mean_usd'])} | {_usd(b['cost_mean_usd'])} |",
                f"| Errors | {a['errors']} | {b['errors']} |"]
    else:
        out += ["| Metric | Value |", "|---|---|",
                f"| Rows | {s.get('rows')} |", f"| Errors | {s.get('errors')} |",
                f"| {_lat_name(exp)} mean / p95 | {_num(m.get('latency_mean_s'), 's')} / {_num(m.get('latency_p95_s'), 's')} |",
                f"| Tokens total | {_num(m.get('tokens_total'))} |",
                f"| Cost total | {_usd(m.get('cost_total_usd'))} |"]
    if r["checks"]:
        out += ["", "## Agreed expectations", "",
                "| Check | Status | Measured | Limit | Note |", "|---|---|---|---|---|"]
        for c in r["checks"]:
            meas = f"{c['measured']:.4g}" if isinstance(c["measured"], float) else c["measured"]
            out.append(f"| {c['check']} | {c['status'].upper()} | {meas} | {c['limit']} | {c['detail']} |")
    out += _md_consistency(r) + _md_critical(r)
    out += ["", "## Failure patterns", ""]
    if r["findings"]:
        for f in r["findings"][:5]:
            out += [f"### {f['title']} ({f['severity']}, {f['count']} rows)", "", f["brief"].split("\n", 2)[-1], ""]
    else:
        out.append("No recurring failure pattern (at least two rows sharing a failure) was found.")
    if r["notable_rows"]:
        out += ["", "## Rows that changed most", ""]
        for row in r["notable_rows"]:
            deltas = ", ".join(f"{k} {v * 100:+.0f}" for k, v in row["deltas"].items() if abs(v) > 1e-9)
            out += [f"**Input:** {_short(row['input'], 200)}", "",
                    f"- {comp['base']['name']}: {_short(row['base_output'])}",
                    f"- {exp['name']}: {_short(row['comparison_output'])}",
                    f"- Score changes: {deltas}", ""]
    out += ["## Method", "",
            f"- Rows: {s.get('rows')}; trials per row: {(exp.get('metadata') or {}).get('trials', 1)}",
            f"- Dataset version: {exp.get('dataset_version') if exp.get('dataset_id') else 'not versioned'}"
            + (f" (split: {(exp.get('metadata') or {})['split']})" if (exp.get('metadata') or {}).get('split') else ""),
            f"- Answers under test: {_under_test(r)}",
            f"- Judges: {', '.join(r['judges']) or 'none (code scorers only)'}",
            f"- Git: {(exp.get('git') or {}).get('commit', 'n/a')[:12]}"
            + (" (uncommitted changes)" if (exp.get("git") or {}).get("dirty") else ""),
            "", "## What this report does not show", ""]
    out += [f"- {g}" for g in r["gaps"]]
    return "\n".join(out) + "\n"


def _consistency_rows(r: dict) -> list[tuple[str, Any, Any, Any]]:
    s, base = r["summary"], r["base_summary"]
    if (s.get("trials") or 1) < 2:
        return []
    base_scores = base.get("scores") or {}
    return [(n, v.get("pass_at_k"), v.get("pass_hat_k"), (base_scores.get(n) or {}).get("pass_hat_k"))
            for n, v in (s.get("scores") or {}).items()]


def _md_consistency(r: dict) -> list[str]:
    rows = _consistency_rows(r)
    if not rows:
        return []
    k = r["summary"]["trials"]
    base = r["comparison"]["base"]["name"] if r["comparison"] else None
    out = ["", f"## Consistency across {k} trials", "",
           f"pass@{k}: the case passed in at least one trial. pass^{k}: it passed in every trial, "
           "which is what a user who asks the same thing again sees.", "",
           f"| Score | pass@{k} | pass^{k} |" + (f" pass^k in {base} |" if base else ""),
           "|---|---|---|" + ("---|" if base else "")]
    for n, at_k, hat_k, b in rows:
        out.append(f"| {n} | {_pct(at_k)} | {_pct(hat_k)} |" + (f" {_pct(b)} |" if base else ""))
    return out


def _md_critical(r: dict) -> list[str]:
    c = r["critical"]
    if not c["cases"]:
        return []
    on = f" on {', '.join(c['scores'])}" if c["scores"] else ""
    out = ["", "## Critical cases", "",
           f"{len(c['failing'])} of {c['cases']} critical cases fail{on}. A critical case is one "
           "the app must never get wrong; one failure can outweigh a better average."]
    if r["comparison"]:
        out.append(f"Against {r['comparison']['base']['name']}: {len(c['new_failures'])} newly "
                   f"failing, {len(c['fixed'])} fixed.")
    if c["failing"]:
        out += ["", "| Input | Failed | Trial |", "|---|---|---|"]
        for f in c["failing"]:
            failed = ", ".join(f["counted"]) or (f.get("error") or "")
            out.append(f"| {_short(f['input'], 120)} | {failed} | {f['trial']} |")
    return out


# -------------------------------------------------------------------- html
_CSS = """
:root{--bg:#fbfaf7;--fg:#1d1d1b;--muted:#6b6a66;--line:#e4e1da;--good:#1f7a4d;--bad:#b3261e;--accent:#3d4fb8}
@media (prefers-color-scheme: dark){:root{--bg:#161615;--fg:#ecebe7;--muted:#a3a19b;--line:#33322f;--good:#5cc28d;--bad:#f2867e;--accent:#9aa8ff}}
body{font:15px/1.55 system-ui,-apple-system,Segoe UI,sans-serif;background:var(--bg);color:var(--fg);max-width:980px;margin:40px auto;padding:0 20px}
h1{font-size:26px;margin:0 0 4px}h2{font-size:18px;margin:32px 0 10px;border-bottom:1px solid var(--line);padding-bottom:6px}
h3{font-size:15px;margin:18px 0 6px}.muted{color:var(--muted)}.verdict{font-size:17px;padding:14px 16px;border-left:4px solid var(--accent);background:color-mix(in srgb,var(--accent) 7%,transparent);margin:16px 0}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}th,td{text-align:left;padding:6px 10px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-weight:600;color:var(--muted);font-size:13px}.good{color:var(--good)}.bad{color:var(--bad)}
.bar{display:inline-block;height:8px;border-radius:2px;background:var(--accent);vertical-align:middle;opacity:.8}
.pill{font-size:12px;padding:1px 8px;border-radius:9px;border:1px solid var(--line)}
pre{white-space:pre-wrap;background:color-mix(in srgb,var(--fg) 4%,transparent);padding:10px;border-radius:6px;font-size:13px}
.row{border:1px solid var(--line);border-radius:8px;padding:10px 14px;margin:10px 0}
"""


def _e(v: Any) -> str:
    return html.escape(str(v))


def _delta_cls(v: float | None) -> str:
    if v is None or abs(v) < 1e-9:
        return ""
    return "good" if v > 0 else "bad"


def to_html(r: dict) -> str:
    exp, s, comp = r["experiment"], r["summary"], r["comparison"]
    h = [f"<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
         # Reports quote outputs of the app under test; even if escaping ever
         # missed a spot, nothing in a report may run script or load a URL.
         "<meta http-equiv='Content-Security-Policy' content=\"default-src 'none'; "
         "style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'\">"
         f"<meta name='viewport' "
         f"content='width=device-width,initial-scale=1'><title>Report: {_e(exp['name'])}</title>"
         f"<style>{_CSS}</style></head><body>",
         f"<h1>Evaluation report: {_e(exp['name'])}</h1>",
         f"<div class='muted'>Project {_e(exp['project'])} · generated {_e(r['generated'])}</div>",
         f"<div class='verdict'>{_e(verdict(r))}</div>", "<h2>Scores</h2><table>"]
    if comp:
        h.append(f"<tr><th>Score</th><th>{_e(comp['base']['name'])}</th><th>{_e(exp['name'])}</th>"
                 "<th>Diff</th><th>95% interval</th><th>Better</th><th>Worse</th></tr>")
        for n, c in comp["scores"].items():
            ci = c.get("ci95")
            ci_s = f"{ci[0] * 100:+.1f} to {ci[1] * 100:+.1f}" if ci else "n/a"
            d = c["diff"]
            h.append(f"<tr><td>{_e(n)}</td><td>{_pct(c['base'])}</td><td>"
                     f"<span class='bar' style='width:{int((c['comparison'] or 0) * 80)}px'></span> "
                     f"{_pct(c['comparison'])}</td><td class='{_delta_cls(d)}'>"
                     f"{'n/a' if d is None else f'{d * 100:+.1f} pts'}</td><td>{ci_s}</td>"
                     f"<td class='good'>{c['improvements']}</td><td class='bad'>{c['regressions']}</td></tr>")
    else:
        h.append("<tr><th>Score</th><th>Mean</th><th>Pass rate</th><th>Rows</th></tr>")
        for n, v in s.get("scores", {}).items():
            h.append(f"<tr><td>{_e(n)}</td><td><span class='bar' style='width:{int((v['mean'] or 0) * 80)}px'>"
                     f"</span> {_pct(v['mean'])}</td><td>{_pct(v['pass_rate'])}</td><td>{v['n']}</td></tr>")
    h.append("</table><h2>Latency, tokens and cost</h2><table>")
    m = s.get("metrics", {})
    if comp:
        a, b = comp["metrics"]["base"], comp["metrics"]["comparison"]
        h.append(f"<tr><th>Metric</th><th>{_e(comp['base']['name'])}</th><th>{_e(exp['name'])}</th></tr>")
        for label, ka in (("Latency mean", "latency_mean_s"), ("Latency p95", "latency_p95_s")):
            h.append(f"<tr><td>{label}</td><td>{_e(_lat(comp, 'base', a[ka]))}</td>"
                     f"<td>{_e(_lat(comp, 'comparison', b[ka]))}</td></tr>")
        h.append(f"<tr><td>Tokens per row</td><td>{_num(a['tokens_mean'])}</td><td>{_num(b['tokens_mean'])}</td></tr>")
        h.append(f"<tr><td>Cost per row</td><td>{_usd(a['cost_mean_usd'])}</td><td>{_usd(b['cost_mean_usd'])}</td></tr>")
        h.append(f"<tr><td>Errors</td><td>{a['errors']}</td><td>{b['errors']}</td></tr>")
    else:
        for label, val in (("Rows", s.get("rows")), ("Errors", s.get("errors")),
                           (f"{_lat_name(exp)} mean", _num(m.get("latency_mean_s"), "s")),
                           (f"{_lat_name(exp)} p95", _num(m.get("latency_p95_s"), "s")),
                           ("Tokens total", m.get("tokens_total")), ("Cost total", _usd(m.get("cost_total_usd")))):
            h.append(f"<tr><td>{label}</td><td>{_e(val)}</td></tr>")
    h.append("</table>")
    if r["checks"]:
        h.append("<h2>Agreed expectations</h2><table><tr><th>Check</th><th>Status</th><th>Measured</th>"
                 "<th>Limit</th><th>Note</th></tr>")
        for c in r["checks"]:
            cls = {"pass": "good", "fail": "bad"}.get(c["status"], "muted")
            meas = f"{c['measured']:.4g}" if isinstance(c["measured"], float) else c["measured"]
            h.append(f"<tr><td>{_e(c['check'])}</td><td class='{cls}'>{c['status'].upper()}</td>"
                     f"<td>{_e(meas)}</td><td>{_e(c['limit'])}</td><td>{_e(c['detail'])}</td></tr>")
        h.append("</table>")
    h += _html_consistency(r) + _html_critical(r)
    h.append("<h2>Failure patterns</h2>")
    if r["findings"]:
        for f in r["findings"][:5]:
            h.append(f"<h3>{_e(f['title'])} <span class='pill'>{f['severity']}</span> "
                     f"<span class='pill'>{f['count']} rows</span></h3><pre>{_e(f['brief'])}</pre>")
    else:
        h.append("<p class='muted'>No recurring failure pattern was found.</p>")
    if r["notable_rows"]:
        h.append("<h2>Rows that changed most</h2>")
        for row in r["notable_rows"]:
            deltas = ", ".join(f"{k} {v * 100:+.0f}" for k, v in row["deltas"].items() if abs(v) > 1e-9)
            h.append(f"<div class='row'><div><b>Input:</b> {_e(_short(row['input'], 220))}</div>"
                     f"<div class='muted'>{_e(comp['base']['name'])}</div><pre>{_e(_short(row['base_output'], 600))}</pre>"
                     f"<div class='muted'>{_e(exp['name'])}</div><pre>{_e(_short(row['comparison_output'], 600))}</pre>"
                     f"<div>Score changes: {_e(deltas)}</div></div>")
    git = exp.get("git") or {}
    h.append("<h2>Method</h2><ul>"
             f"<li>Rows: {s.get('rows')}; trials per row: {(exp.get('metadata') or {}).get('trials', 1)}</li>"
             f"<li>Dataset version: {_e(exp.get('dataset_version') if exp.get('dataset_id') else 'not versioned')}"
             f"{_e(' (split: ' + str((exp.get('metadata') or {})['split']) + ')') if (exp.get('metadata') or {}).get('split') else ''}</li>"
             f"<li>Answers under test: {_e(_under_test(r))}</li>"
             f"<li>Judges: {_e(', '.join(r['judges']) or 'none (code scorers only)')}</li>"
             f"<li>Git: {_e(git.get('commit', 'n/a')[:12])}{' (uncommitted changes)' if git.get('dirty') else ''}</li></ul>")
    h.append("<h2>What this report does not show</h2><ul>")
    h += [f"<li>{_e(g)}</li>" for g in r["gaps"]]
    h.append("</ul></body></html>")
    return "\n".join(h)


def _html_consistency(r: dict) -> list[str]:
    rows = _consistency_rows(r)
    if not rows:
        return []
    k = r["summary"]["trials"]
    base = r["comparison"]["base"]["name"] if r["comparison"] else None
    h = [f"<h2>Consistency across {k} trials</h2>",
         f"<p class='muted'>pass@{k}: passed in at least one trial. pass^{k}: passed in every "
         "trial, which is what a user who asks the same thing again sees.</p>",
         f"<table><tr><th>Score</th><th>pass@{k}</th><th>pass^{k}</th>"
         + (f"<th>pass^k in {_e(base)}</th>" if base else "") + "</tr>"]
    for n, at_k, hat_k, b in rows:
        h.append(f"<tr><td>{_e(n)}</td><td>{_pct(at_k)}</td><td>{_pct(hat_k)}</td>"
                 + (f"<td>{_pct(b)}</td>" if base else "") + "</tr>")
    h.append("</table>")
    return h


def _html_critical(r: dict) -> list[str]:
    c = r["critical"]
    if not c["cases"]:
        return []
    on = f" on {', '.join(c['scores'])}" if c["scores"] else ""
    cls = "bad" if c["failing"] else "good"
    h = ["<h2>Critical cases</h2>",
         f"<p><b class='{cls}'>{len(c['failing'])} of {c['cases']} critical cases fail{_e(on)}.</b> "
         "A critical case is one the app must never get wrong; one failure can outweigh a better "
         "average.</p>"]
    if r["comparison"]:
        h.append(f"<p>Against {_e(r['comparison']['base']['name'])}: {len(c['new_failures'])} newly "
                 f"failing, {len(c['fixed'])} fixed.</p>")
    if c["failing"]:
        h.append("<table><tr><th>Input</th><th>Failed</th><th>Trial</th></tr>")
        for f in c["failing"]:
            failed = ", ".join(f["counted"]) or (f.get("error") or "")
            h.append(f"<tr><td>{_e(_short(f['input'], 160))}</td><td class='bad'>{_e(failed)}</td>"
                     f"<td>{f['trial']}</td></tr>")
        h.append("</table>")
    return h


# ------------------------------------------------------------ PR comment
GATE_MARKER = "<!-- cerebrotrust-gate:{name} -->"


def to_gate_comment(r: dict, checks: list[dict], passed: bool, strict: bool = False) -> str:
    """A short Markdown summary of a gate run, for a pull-request comment or a CI job summary.

    It starts with a hidden marker naming the experiment, so CI can find its
    own earlier comment and update it instead of adding one per push. It
    leads with what failed, keeps every check one click away, and keeps the
    report's "does not show" list, because a green tick hides gaps best.
    """
    exp = r["experiment"]
    head = "PASS" if passed else "FAIL"
    mode = " (strict: unmeasured checks fail)" if strict else ""
    out = [GATE_MARKER.format(name=exp["name"]),
           f"### Cerebrotrust gate: `{exp['name']}` {head}{mode}", "",
           f"**Verdict:** {verdict(r)}", ""]
    bad = [c for c in checks if c["status"] == "fail" or (strict and c["status"] == "unmeasured")]
    if bad:
        out += ["| Check | Status | Measured | Limit | Note |", "|---|---|---|---|---|"]
        out += [_check_row(c) for c in bad]
        out.append("")
    crit = r["critical"]
    if crit["cases"]:
        line = f"**Critical cases:** {len(crit['failing'])} of {crit['cases']} fail"
        if r["comparison"]:
            line += (f"; against `{r['comparison']['base']['name']}`, "
                     f"{len(crit['new_failures'])} newly failing, {len(crit['fixed'])} fixed")
        out += [line + ".", ""]
        for f in crit["failing"][:5]:
            # trace text in a code span: no rendering, no @mentions from the observed app
            text = _short(f["input"], 120).replace("`", "'").replace("\n", " ")
            out.append(f"- `{text}`: {', '.join(f['counted']) or f.get('error') or ''}")
        if crit["failing"]:
            out.append("")
    comp = r["comparison"]
    if comp:
        out += [f"<details><summary>Scores against <code>{_e(comp['base']['name'])}</code></summary>",
                "", "| Score | Base | This run | Diff | 95% interval |", "|---|---|---|---|---|"]
        for n, c in comp["scores"].items():
            ci = c.get("ci95")
            ci_s = (f"{ci[0] * 100:+.1f} to {ci[1] * 100:+.1f}" if ci else "n/a") + (
                "" if c.get("significant") or not c["diff"] else " (noise)")
            diff = f"{c['diff'] * 100:+.1f} pts" if c["diff"] is not None else "n/a"
            out.append(f"| {n} | {_pct(c['base'])} | {_pct(c['comparison'])} | {diff} | {ci_s} |")
        out += ["", "</details>", ""]
    out += [f"<details><summary>All {len(checks)} checks</summary>", "",
            "| Check | Status | Measured | Limit | Note |", "|---|---|---|---|---|"]
    out += [_check_row(c) for c in checks]
    out += ["", "</details>", "", "<details><summary>What this run does not show</summary>", ""]
    out += [f"- {g}" for g in r["gaps"]]
    out += ["", "</details>"]
    return "\n".join(out) + "\n"


def _check_row(c: dict) -> str:
    meas = f"{c['measured']:.4g}" if isinstance(c["measured"], float) else c["measured"]
    cell = lambda v: str(v).replace("|", "/").replace("\n", " ")  # noqa: E731
    return (f"| {cell(c['check'])} | {c['status'].upper()} | {cell(meas)} | {cell(c['limit'])} "
            f"| {cell(c['detail'])} |")
