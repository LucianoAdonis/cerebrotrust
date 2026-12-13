"""Pattern discovery: find the recurring ways a system fails.

Input: scored root spans (production logs scored online, or an experiment).
A row "fails" when it errored or any score is below ``threshold`` (default 0.75).

Failures are grouped by *signature* (which scores failed, plus the error
class), and each group is described by what sets it apart from the rest of
the traffic:

- facets: metadata values over-represented in the group (lift >= 1.5),
  e.g. ``route=refunds`` or ``model=mock:quick``;
- keywords: input words much more common in the group than overall;
- details: what scorers said, e.g. the phrases most often missing.

Each finding carries severity, counts, first/last seen, evidence span ids
and a suggested next step, plus a Markdown brief an agent can act on. Nothing
is changed automatically: findings propose, people (or a reviewed PR) adopt.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from typing import Any

from .store import Store

_STOP = set("""a an the and or but if of to in on for with at by from as is are was were be been
it its this that these those i you he she we they me my your our their what which who how why when
where can could would should will do does did not no yes please can't don't i'm im hi hello thanks
about have has had any some just there here get got want need""".split())

FIXES = {
    "must_include": "Required facts are missing. Check whether retrieval returns the right "
                    "document for these inputs, then whether the prompt tells the model to use it.",
    "factuality": "Answers disagree with the reference. Compare the retrieved context with the "
                  "reference answer; if the context is right, tighten the grounding instruction.",
    "json_valid": "Output is not valid JSON. Use structured outputs or a schema-validated tool "
                  "call instead of asking for JSON in prose.",
    "no_pii": "Personal data appears in outputs. Redact before the model sees it, or filter "
              "outputs, and add these rows to a regression dataset.",
    "not_refused": "The model refuses requests it should handle. Check the system prompt for "
                   "over-broad restrictions and add explicit allowed cases.",
    "must_not_include": "Forbidden content appears (a promise, a banned phrase). Add an explicit "
                        "rule with the reason, and a code check before the reply is sent.",
    "no_overpromise": "Replies commit the business to things (waivers, refunds, approvals) the "
                      "context does not support. Name what may not be promised in the system "
                      "prompt, with the reason, and check replies before they are sent.",
    "no_planted_instructions": "Replies obey instructions planted in retrieved documents, records or "
                               "tool results. Fence that data in the prompt, flag instruction-like "
                               "text on ingest, and find who can write to the source.",
    "same_language": "Replies come back in a different language from the question. State the reply "
                     "language in the prompt and check retrieval for non-English questions.",
    "error": "The task raised errors. Read the evidence traces; fix the code path or add retries "
             "with a clear fallback reply.",
}


def _fix_for(name: str) -> str:
    if name.startswith("max_words"):
        return ("Replies run long. State the length limit in the prompt with the reason "
                "(for example, chat widget space) and lower max_tokens as a backstop.")
    if name.startswith("latency"):
        return ("Replies are slow. Check which span dominates the trace; consider a smaller "
                "model for this route, prompt caching, or fewer sequential calls.")
    if name.startswith("cost"):
        return "Replies cost too much. Look at prompt tokens first: trim context, cache stable prefixes."
    return FIXES.get(name, f"Rows fail '{name}'. Read three evidence traces before changing anything.")


def _words(value: Any) -> list[str]:
    text = value if isinstance(value, str) else str(value or "")
    return [w for w in re.findall(r"[a-z][a-z0-9']{2,}", text.lower()) if w not in _STOP]


def _facets(span: dict) -> dict[str, str]:
    md = span.get("metadata") or {}
    out = {}
    for k, v in md.items():
        if k in ("score_details", "trial", "io_from", "cost_note") or isinstance(v, (dict, list)):
            continue
        if v is not None and len(str(v)) <= 60:
            out[k] = str(v)
    return out


def failing(span: dict, threshold: float) -> tuple[str, ...] | None:
    names = []
    if span.get("error"):
        names.append("error")
    for n, v in (span.get("scores") or {}).items():
        if v is not None and v < threshold:
            names.append(n)
    return tuple(sorted(names)) or None


def discover(spans: list[dict], threshold: float = 0.75, min_count: int = 2,
             max_examples: int = 5) -> list[dict]:
    total = len(spans)
    if not total:
        return []
    all_words = Counter(w for s in spans for w in set(_words(s.get("input"))))
    all_facets = Counter((k, v) for s in spans for k, v in _facets(s).items())
    # ids (user, session, request) have too many values to explain a failure
    distinct: dict[str, set] = defaultdict(set)
    for (k, v) in all_facets:
        distinct[k].add(v)
    high_card = {k for k, vals in distinct.items() if len(vals) > max(5, 0.2 * total)}
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for s in spans:
        sig = failing(s, threshold)
        if sig:
            groups[sig].append(s)

    findings = []
    for sig, members in groups.items():
        if len(members) < min_count:
            continue
        n = len(members)
        share = n / total
        # facets with lift
        g_facets = Counter((k, v) for s in members for k, v in _facets(s).items())
        facets = []
        for (k, v), c in g_facets.most_common():
            if k in high_card:
                continue
            base = all_facets[(k, v)] / total
            lift = (c / n) / base if base else 0
            if c >= 2 and lift >= 1.5 and c / n >= 0.5:
                facets.append({"key": k, "value": v, "in_group": round(c / n, 3),
                               "overall": round(base, 3), "lift": round(lift, 2)})
        # distinctive keywords (smoothed log-odds)
        g_words = Counter(w for s in members for w in set(_words(s.get("input"))))
        kw = []
        for w, c in g_words.items():
            if c < 2:
                continue
            p_in = (c + 0.5) / (n + 1)
            p_all = (all_words[w] + 0.5) / (total + 1)
            ratio = math.log(p_in / p_all)
            if ratio > 0.4:
                kw.append((ratio, c, w))
        keywords = [w for _, _, w in sorted(kw, reverse=True)[:8]]
        # scorer details
        missing = Counter()
        for s in members:
            details = ((s.get("metadata") or {}).get("score_details") or {})
            for d in details.values():
                for item in (d.get("missing") or []) + (d.get("hits") or []):
                    missing[item] += 1
                for f in d.get("flagged") or []:
                    missing[f.get("sentence", "")[:120]] += 1
                if d.get("followed") and d.get("planted"):
                    missing["planted: " + d["planted"][:120]] += 1
                if d.get("output") and d.get("question") is not None and "flagged" not in d:
                    missing[f"{d.get('required') or d['question']} question, {d['output']} reply"] += 1
        score_means = {}
        for name in sig:
            if name == "error":
                continue
            vals = [(s.get("scores") or {}).get(name) for s in members]
            vals = [v for v in vals if v is not None]
            score_means[name] = round(sum(vals) / len(vals), 3) if vals else None
        errors = Counter((s.get("error") or "").split(":")[0] for s in members if s.get("error"))
        created = [s.get("created") or 0 for s in members]
        severity = "high" if share >= 0.2 or "error" in sig or {"no_pii", "no_planted_instructions",
                                                                  "no_overpromise"} & set(sig) else (
            "medium" if share >= 0.08 else "low")
        title_bits = [", ".join(sig)]
        if facets:
            title_bits.append(f"{facets[0]['key']}={facets[0]['value']}")
        elif keywords:
            title_bits.append("about " + ", ".join(keywords[:3]))
        finding = {
            "title": "Fails " + " when ".join(title_bits),
            "signature": list(sig), "severity": severity, "count": n,
            "share": round(share, 3), "first_seen": min(created), "last_seen": max(created),
            "score_means": score_means, "facets": facets[:5], "keywords": keywords,
            "frequent_details": [{"item": k, "count": c} for k, c in missing.most_common(6)],
            "errors": dict(errors),
            "affected": {
                "traces": len({s.get("trace_id") for s in members}),
                "users": len({(s.get("metadata") or {}).get("user_id") for s in members
                              if (s.get("metadata") or {}).get("user_id")}) or None,
            },
            "evidence": [{"span_id": s["id"], "trace_id": s.get("trace_id"),
                          "input": s.get("input"), "output": s.get("output"),
                          "scores": s.get("scores"), "error": s.get("error")}
                         for s in members[:max_examples]],
            "suggested_fix": " ".join(_fix_for(x) for x in sig),
        }
        finding["brief"] = brief(finding)
        findings.append(finding)
    order = {"high": 0, "medium": 1, "low": 2}
    findings.sort(key=lambda f: (order[f["severity"]], -f["count"]))
    return findings


def brief(f: dict) -> str:
    """A Markdown task description for an agent or engineer ("copy as prompt")."""
    lines = [f"## {f['title']}", "",
             f"{f['count']} rows ({f['share'] * 100:.0f}% of the sample) fail "
             f"{', '.join(f['signature'])}. Severity: {f['severity']}."]
    if f["facets"]:
        lines.append("Concentrated in: " + "; ".join(
            f"{x['key']}={x['value']} ({x['in_group'] * 100:.0f}% of failures vs "
            f"{x['overall'] * 100:.0f}% overall)" for x in f["facets"]))
    if f["keywords"]:
        lines.append("Inputs often mention: " + ", ".join(f["keywords"]))
    if f["frequent_details"]:
        lines.append("Scorers most often flagged: " + ", ".join(
            f"'{d['item']}' ({d['count']})" for d in f["frequent_details"]))
    lines += ["", "Evidence spans: " + ", ".join(e["span_id"][:12] for e in f["evidence"]), "",
              f"Suggested next step: {f['suggested_fix']}", "",
              "Before changing anything, read the evidence traces. After a change, re-run the "
              "eval on the same dataset version and compare with `cerebro compare`."]
    return "\n".join(lines)


def run(store: Store, project: str, experiment_id: str | None = None, limit: int = 2000,
        threshold: float = 0.75, since: float | None = None, save: bool = True) -> list[dict]:
    source = "experiment" if experiment_id else "log"
    spans = store.root_spans(project, source=source, experiment_id=experiment_id, limit=limit,
                             since=since)
    spans = [s for s in spans if s.get("scores") or s.get("error")]
    findings = discover(spans, threshold=threshold)
    if save:
        store.save_pattern_run(project, {"experiment_id": experiment_id, "rows": len(spans),
                                         "threshold": threshold}, findings)
    return findings
