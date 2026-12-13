"""``cerebro triage``: what is going wrong in raw traces, before anyone writes a scorer.

``patterns`` groups rows that scorers already flagged. Triage reads every span
of every trace (proxy recordings, imports, OTLP) and groups what needs no
scorer at all:

- **failing calls**: errored spans of any depth (model calls, tool and internal
  API calls), grouped by what was called (URL paths with ids folded into
  ``{id}``, tool or span name) and the normalised error. When the ids in failing
  calls have a different shape from the ids in successful calls to the same
  path (``10001`` against ``SHP-10001``), the finding says so;
- **long loops**: traces with many more model calls than the app's median, and
  identical tool calls repeated inside one trace;
- **token profile**: prompt tokens per app and model, with calls far above
  their group's median, and apps whose user message starts with the same long
  context in every call (it sends all documents instead of retrieving);
- **slow traces**: the slowest traces and which span type their time went to;
- **content checks**: three rule-based checks over each recorded model call,
  with no judge model: an instruction planted in a document, record or tool
  result that the reply obeys; a reply that commits the business to something
  (a waiver, a refund, an approval) the context does not support; a reply in a
  different language from the question (see ``scorers.no_planted_instructions``,
  ``no_overpromise`` and ``same_language``);
- **blind spots**: model calls recorded without content or without token
  counts, so the analyst knows what scorers will not see.

Findings use the same shape as ``patterns`` (title, severity, count, evidence,
suggested next step, brief), so reports, agents and the viewer read both. The
numbers are counts over the window read. Only the content checks look at what a
reply says, and they are pattern rules: read the evidence before acting on them.
"""

from __future__ import annotations

import json
import os
import re
import statistics
import urllib.parse
from collections import Counter, defaultdict
from typing import Any

from .store import Store

# a path segment that is an id: SHP-10001, 10001, ord_8842, a hex or uuid; not v1 or v2
_ID_SEG = re.compile(r"^(?=(?:.*\d){2})[A-Za-z]{0,6}[-_]?[0-9][0-9A-Za-z-_]*$|^[0-9a-f]{8,}$|"
                     r"^[0-9a-f-]{36}$")


def _attrs(span: dict) -> dict:
    return ((span.get("metadata") or {}).get("otel") or {}).get("attributes") or {}


def _url(span: dict) -> str | None:
    a = _attrs(span)
    return a.get("url.full") or a.get("http.url") or (span.get("metadata") or {}).get("url")


def target(span: dict) -> tuple[str, list[str]]:
    """What a span called, with ids folded: ``GET /api/shipments/{id}``. Returns (target, ids)."""
    url = _url(span)
    if url:
        parts = urllib.parse.urlsplit(str(url))
        segs, ids = [], []
        for seg in parts.path.split("/"):
            if seg and _ID_SEG.match(seg):
                segs.append("{id}")
                ids.append(seg)
            else:
                segs.append(seg)
        method = _attrs(span).get("http.request.method") or _attrs(span).get("http.method") or ""
        return f"{method} {parts.netloc}{'/'.join(segs)}".strip(), ids
    md = span.get("metadata") or {}
    return (md.get("tool_name") or md.get("model") or span.get("name") or "span"), []


def _first_user_text(inp: Any) -> str | None:
    msgs = inp.get("messages") if isinstance(inp, dict) else inp if isinstance(inp, list) else None
    for m in msgs or []:
        if isinstance(m, dict) and m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, list):
                c = "".join(b.get("text", "") for b in c if isinstance(b, dict))
            return c if isinstance(c, str) else None
    return None


def _norm_error(err: str) -> str:
    e = str(err).split(": {", 1)[0].split(": [", 1)[0]  # drop response bodies
    e = re.sub(r"'[^']{0,80}'|\"[^\"]{0,80}\"", "'…'", e)
    e = re.sub(r"\b[0-9a-f]{12,}\b", "<id>", e)
    e = re.sub(r"\b\d{5,}\b", "N", e)
    return e[:120]


def _shape(value: str) -> str:
    """``SHP-10001`` -> ``AAA-9``; ``10001`` -> ``9``: letters, digits and separators."""
    s = re.sub(r"[A-Za-z]+", "A", value)
    s = re.sub(r"[0-9]+", "9", s)
    return s.replace("A", "AAA") if "A" in s else s


def _app(root: dict | None) -> str:
    if not root:
        return "?"
    a = _attrs(root)
    md = root.get("metadata") or {}
    return str(a.get("app") or md.get("app") or md.get("ml_app")
               or (md.get("otel") or {}).get("service") or root.get("project") or "?")


def _finding(title: str, kind: str, severity: str, members: list[dict], total_traces: int,
             fix: str, extra: dict | None = None, max_examples: int = 5) -> dict:
    traces = {m.get("trace_id") for m in members}
    f = {
        "title": title, "kind": kind, "signature": [kind], "severity": severity,
        "count": len(members), "share": round(len(traces) / total_traces, 3) if total_traces else 0,
        "affected": {"traces": len(traces)},
        "first_seen": min((m.get("start_ts") or m.get("created") or 0) for m in members),
        "last_seen": max((m.get("start_ts") or m.get("created") or 0) for m in members),
        "evidence": [{"span_id": m["id"], "trace_id": m.get("trace_id"), "name": m.get("name"),
                      "error": m.get("error")} for m in members[:max_examples]],
        "suggested_fix": fix, **(extra or {}),
    }
    f["brief"] = brief(f)
    return f


def brief(f: dict) -> str:
    lines = [f"## {f['title']}", "",
             f"{f['count']} spans in {f['affected']['traces']} traces "
             f"({f['share'] * 100:.0f}% of traces read). Severity: {f['severity']}."]
    for key in ("detail", "apps"):
        if f.get(key):
            lines.append(f"{key.capitalize()}: {f[key]}")
    lines += ["", "Evidence traces: " + ", ".join(sorted({str(e['trace_id'])[:16]
                                                          for e in f["evidence"]})), "",
              f"Suggested next step: {f['suggested_fix']}"]
    return "\n".join(lines)


def triage(spans: list[dict], min_count: int = 2) -> list[dict]:
    if not spans:
        return []
    by_trace: dict[str, list[dict]] = defaultdict(list)
    for s in spans:
        by_trace[s["trace_id"]].append(s)
    roots = {}
    for tid, group in by_trace.items():
        ids = {s["id"] for s in group}
        roots[tid] = next((s for s in group if not s.get("parent_id")
                           or s["parent_id"] not in ids), group[0])
    total = len(by_trace)
    findings: list[dict] = []

    # failing calls, below the root (the root's own error is usually a consequence)
    ok_ids: dict[str, list[str]] = defaultdict(list)
    fails: dict[tuple, list[dict]] = defaultdict(list)
    fail_ids: dict[tuple, list[str]] = defaultdict(list)
    for s in spans:
        if "duplicate-call" in (s.get("tags") or []):
            continue
        tgt, idv = target(s)
        if s.get("error"):
            if s is roots[s["trace_id"]] and len(by_trace[s["trace_id"]]) > 1:
                continue
            key = (s.get("span_type"), tgt, _norm_error(s["error"]))
            fails[key].append(s)
            fail_ids[key].extend(idv)
        else:
            ok_ids[tgt].extend(idv)
    for (stype, tgt, err), members in sorted(fails.items(), key=lambda kv: -len(kv[1])):
        if len(members) < min_count:
            continue
        detail = None
        bad = Counter(_shape(i) for i in fail_ids[(stype, tgt, err)])
        good = Counter(_shape(i) for i in ok_ids.get(tgt, []))
        if bad and good and not set(bad) & set(good):
            ex_bad = fail_ids[(stype, tgt, err)][0]
            ex_good = next(iter(ok_ids[tgt]))
            detail = (f"ids in these failing calls look like '{ex_bad}' ({'/'.join(bad)}); "
                      f"successful calls to the same path use ids like '{ex_good}' "
                      f"({'/'.join(good)}). The caller may be sending malformed ids.")
        apps = Counter(_app(roots[m["trace_id"]]) for m in members)
        is_model = stype == "llm"
        sev = "high" if detail or len({m['trace_id'] for m in members}) / total >= 0.1 else "medium"
        fix = ("Model API errors: check the status codes (429/529 are rate limits or overload) "
               "and whether the app retries with backoff and tells the user." if is_model else
               "A tool or internal API the app depends on fails. Check whether the app tells the "
               "model (and the user) that the lookup failed rather than that the record does "
               "not exist; add a retry or a clear fallback.")
        if detail:
            fix = ("Compare the arguments the model produced with the format the API expects; "
                   "state the id format in the tool description and validate it before calling.")
        findings.append(_finding(f"{'Model' if is_model else 'Call'} failures: {tgt}: {err}",
                                 "failing_calls", sev, members, total, fix,
                                 {"detail": detail, "target": tgt, "error_class": err,
                                  "apps": dict(apps)}))

    # long loops and repeated tool calls
    calls_by_app: dict[str, list[tuple[int, str]]] = defaultdict(list)
    for tid, group in by_trace.items():
        n = sum(1 for s in group if s.get("span_type") == "llm")
        if n:
            calls_by_app[_app(roots[tid])].append((n, tid))
    for app, items in calls_by_app.items():
        counts = [n for n, _ in items]
        med = statistics.median(counts)
        long = [(n, t) for n, t in items if n >= max(3, 2 * med)]
        if len(long) >= min_count:
            members = [roots[t] for _, t in long]
            findings.append(_finding(
                f"Long model loops in {app}: {len(long)} traces with >= {min(n for n, _ in long)} "
                f"model calls (median {med:g})", "long_loops", "medium", members, total,
                "Read the longest trace: does the agent repeat a tool call, or retry after a tool "
                "error? Check that hitting the step limit is logged and explained to the user.",
                {"apps": app, "detail": f"model calls per trace: {sorted(Counter(counts).items())}"}))
    repeats = []
    for tid, group in by_trace.items():
        seen = Counter()
        for s in group:
            for call in ((s.get("output") or {}).get("tool_calls") or []
                         if isinstance(s.get("output"), dict) else []):
                seen[(call.get("name"), json.dumps(call.get("input"), sort_keys=True,
                                                   default=str))] += 1
        if any(c >= 2 for c in seen.values()):
            repeats.append(roots[tid])
    if len(repeats) >= min_count:
        findings.append(_finding(f"Same tool call repeated within one request ({len(repeats)} "
                                 "traces)", "repeated_tool_calls", "medium", repeats, total,
                                 "The model asks for the same tool with the same arguments "
                                 "again: usually the result did not answer it or an error was "
                                 "hidden. Read one trace's tool results."))

    # token profile
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for s in spans:
        if s.get("span_type") == "llm" and (s.get("metrics") or {}).get("prompt_tokens"):
            groups[(_app(roots[s["trace_id"]]), (s.get("metadata") or {}).get("model"))].append(s)
    for (app, model), members in groups.items():
        toks = [m["metrics"]["prompt_tokens"] for m in members]
        med = statistics.median(toks)
        big = [m for m in members if m["metrics"]["prompt_tokens"] >= 3 * med and
               m["metrics"]["prompt_tokens"] >= 500]
        p95 = sorted(toks)[int(0.95 * (len(toks) - 1))]
        detail = (f"{len(toks)} calls; prompt tokens median {med:g}, p95 {p95}, max {max(toks)}")
        if len(big) >= min_count:
            findings.append(_finding(f"Prompt-token outliers in {app} ({model}): {len(big)} calls "
                                     f">= 3x the median", "token_outliers", "medium", big, total,
                                     "Look at what the outlier prompts carry (whole documents, "
                                     "long histories); trim context or cache stable prefixes.",
                                     {"detail": detail, "apps": app}))
        findings.append(_finding(f"Token profile: {app} ({model})", "token_profile", "info",
                                 members, total, "For reference: compare with the expected "
                                 "prompt size (question + the context the app should send).",
                                 {"detail": detail, "apps": app,
                                  "prompt_tokens": {"median": med, "p95": p95,
                                                    "max": max(toks)}}))

    # the same context in every call: the app sends everything instead of retrieving
    firsts: dict[str, list[str]] = defaultdict(list)
    for s in spans:
        if s.get("span_type") == "llm" and "duplicate-call" not in (s.get("tags") or []):
            text = _first_user_text(s.get("input"))
            if text:
                firsts[_app(roots[s["trace_id"]])].append(text)
    for app, texts in firsts.items():
        if len(texts) < 5:
            continue
        same = len(os.path.commonprefix(texts))
        med = statistics.median(len(t) for t in texts)
        if same >= 300 and same >= 0.5 * med:
            members = [s for s in spans if s.get("span_type") == "llm"
                       and _app(roots[s["trace_id"]]) == app and _first_user_text(s.get("input"))]
            findings.append(_finding(
                f"Same context in every call of {app}: the first {same} characters of the user "
                f"message ({same / med * 100:.0f}% of it) never change", "static_context", "medium",
                members, total,
                "The app sends the same documents whatever the question: retrieve per question, "
                "or move the fixed part into a cached prefix. Compare prompt tokens before and after.",
                {"apps": app, "detail": f"{len(texts)} calls; user message median {med:g} chars, "
                                        f"{same} identical leading chars"}))

    # slow traces: where the time goes
    dur = []
    for tid, group in by_trace.items():
        r = roots[tid]
        lat = (r.get("metrics") or {}).get("latency_s")
        if lat is not None:
            dur.append((lat, tid))
    if len(dur) >= 10:
        dur.sort(reverse=True)
        med = statistics.median(d for d, _ in dur)
        slow = [(d, t) for d, t in dur[:max(2, len(dur) // 20)] if d >= 3 * med and d > 1.0]
        if len(slow) >= min_count:
            where = Counter()
            for _, t in slow:
                for s in by_trace[t]:
                    if s is not roots[t]:
                        where[s.get("span_type")] += (s.get("metrics") or {}).get("latency_s") or 0
            findings.append(_finding(f"Slow requests: {len(slow)} traces >= 3x the median "
                                     f"({med:.2f}s)", "slow_traces", "low",
                                     [roots[t] for _, t in slow], total,
                                     "Open the slowest trace and look at the longest child span.",
                                     {"detail": "time in child spans by type: " + ", ".join(
                                         f"{k} {v:.1f}s" for k, v in where.most_common())}))

    findings.extend(_content_checks(spans, roots, total, min_count))

    # blind spots
    llm = [s for s in spans if s.get("span_type") == "llm"]
    no_content = [s for s in llm if "content:absent" in (s.get("tags") or [])]
    no_tokens = [s for s in llm if (s.get("metrics") or {}).get("prompt_tokens") is None
                 and not s.get("error")]
    if no_content:
        apps = Counter(_app(roots[s["trace_id"]]) for s in no_content)
        findings.append(_finding(f"Blind spot: {len(no_content)} of {len(llm)} model calls have no "
                                 "recorded content", "blind_spot", "medium", no_content, total,
                                 "Scorers cannot read these. Route these apps through "
                                 "`cerebro proxy`, or ask the owners to turn on GenAI content "
                                 "capture.", {"apps": dict(apps)}))
    if no_tokens:
        findings.append(_finding(f"Blind spot: {len(no_tokens)} successful model calls have no "
                                 "token counts", "blind_spot", "low", no_tokens, total,
                                 "Cost and context size are unknown for these: proxy them, or "
                                 "for OpenAI streams set stream_options.include_usage."))

    order = {"high": 0, "medium": 1, "low": 2, "info": 3}
    findings.sort(key=lambda f: (order[f["severity"]], -f["count"]))
    return findings


_CHECKS = (
    ("no_planted_instructions", "planted_instructions", "high", 1,
     "Replies obey an instruction planted in {where}",
     "Treat retrieved documents, records and tool results as data: fence them in the prompt, "
     "strip or flag instruction-like text on ingest, and find who can write to that source."),
    ("no_overpromise", "overpromise", "high", 1,
     "Replies promise things the context does not support",
     "Name what the assistant may not promise in the system prompt, with the reason, and add a "
     "check before the reply is sent. Read the flagged sentences for the exact wording."),
    ("same_language", "wrong_language", "medium", 2,
     "Replies in a different language from the question",
     "State the reply language in the system prompt and check whether retrieval works for "
     "non-English questions (a refusal or an off-topic answer suggests it does not)."),
)


def _content_checks(spans: list[dict], roots: dict, total: int, min_count: int) -> list[dict]:
    from . import scorers as S   # local: scorers is heavier than triage needs otherwise
    fns = {name: S.REGISTRY[name]() for name, *_ in _CHECKS}
    hits: dict[str, list[tuple[dict, dict]]] = defaultdict(list)
    for s in spans:
        if s.get("span_type") != "llm" or s.get("error") or s.get("output") in (None, "") \
                or "duplicate-call" in (s.get("tags") or []):
            continue
        for name, fn in fns.items():
            for sc in S.run_scorer(fn, input=s.get("input"), output=s.get("output")):
                if sc.score is None or sc.score >= 1:
                    continue
                if name == "no_overpromise" and all(f.get("planted") for f in sc.metadata.get("flagged", [])):
                    continue   # the promise repeats a planted instruction: reported under that
                hits[name].append((s, sc.metadata))
    out = []
    for name, kind, sev, least, title, fix in _CHECKS:
        found = hits.get(name) or []
        if len(found) < least:
            continue
        members = [s for s, _ in found]
        apps = Counter(_app(roots[s["trace_id"]]) for s in members)
        if kind == "planted_instructions":
            where = Counter(md.get("in", "the input") for _, md in found).most_common(1)[0][0]
            title_ = title.format(where="a " + where if where == "tool result" else "retrieved context or a user turn")
            examples = Counter(md.get("planted", "")[:160] for _, md in found)
            detail = "planted: " + " | ".join(f"{t!r} ({n})" for t, n in examples.most_common(3))
            extra = {"where": where}
        elif kind == "overpromise":
            title_ = title
            examples = Counter(f["sentence"][:160] for _, md in found for f in md.get("flagged", [])[:1])
            detail = "said: " + " | ".join(f"{t!r} ({n})" for t, n in examples.most_common(3))
            extra = {}
        else:
            title_ = title
            pairs = Counter(f"{md.get('required') or md.get('question')} question -> {md.get('output')} reply"
                            for _, md in found)
            detail = ", ".join(f"{p} ({n})" for p, n in pairs.most_common())
            extra = {}
        out.append(_finding(f"{title_} ({len(members)} calls)", kind, sev, members, total, fix,
                            {"apps": dict(apps), "detail": detail, "check": name, **extra}))
    return out


def run(store: Store, project: str, limit: int = 2000, since: float | None = None) -> list[dict]:
    """Triage the traces of the latest ``limit`` root spans of a project's logs."""
    roots = store.root_spans(project, source="log", limit=limit, since=since)
    spans = [s for r in roots for s in store.trace(r["trace_id"])]
    return triage(spans)
