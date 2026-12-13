"""Online scoring: apply scorers to production logs after the fact.

Scorers are named by spec strings so they can live in ``cerebrotrust.toml``:

    [online]
    scorers = ["no_pii", "not_refused", "max_words:120", "latency_under:3",
               "no_overpromise", "no_planted_instructions", "same_language"]
    sample_rate = 1.0

``no_overpromise``, ``no_planted_instructions`` and ``same_language`` read the
recorded request (system prompt, retrieved context, tool results), so they are
at their strongest here. What each scorer said (the flagged sentence, the
planted text) is kept in the span's ``metadata.score_details``.

Only root spans of the ``log`` source are scored, and a score already present
on a span is not recomputed. LLM judges work here too
(``"rubric:Answer cites a policy"``), but each one is a model call per log
row: sample before you turn them on for real traffic.
"""

from __future__ import annotations

import inspect
import random
from typing import Callable

from . import scorers as S
from .store import Store


def parse_scorer_spec(spec: str) -> Callable:
    name, _, arg = spec.partition(":")
    factory = S.REGISTRY.get(name)
    if factory is None:
        raise KeyError(f"unknown scorer '{name}'. Known: {sorted(S.REGISTRY)}")
    if not arg:
        return factory()
    if name in ("max_words",):
        return factory(int(arg))
    if name in ("latency_under", "cost_under"):
        return factory(float(arg))
    if name in ("must_not_include",):
        return factory([p.strip() for p in arg.split("|")])
    if name == "regex_match":
        return factory(arg)
    if name == "rubric":
        return factory(arg)
    if name == "no_pii":
        return factory(allow=[a.strip() for a in arg.split("|")])
    if name in ("factuality",):
        return factory(model=arg)
    return factory()


def score_logs(store: Store, project: str, specs: list[str], limit: int = 500,
               sample_rate: float = 1.0, seed: int | None = None) -> dict:
    fns = [parse_scorer_spec(s) for s in specs]
    rng = random.Random(seed)
    scored = skipped = 0
    blank: set[str] = set()
    for span in store.root_spans(project, source="log", limit=limit):
        if sample_rate < 1.0 and rng.random() > sample_rate:
            skipped += 1
            continue
        have = set((span.get("scores") or {}).keys())
        new: dict = {}
        details: dict = {}
        for fn in fns:
            if S.scorer_name(fn) in have:
                continue
            if span.get("output") is None and _reads_output(fn):
                # nothing recorded (content capture off, redacted, or a failed call): the
                # check is unmeasured, not passed
                new[S.scorer_name(fn)] = None
                blank.add(span["id"])
                continue
            for sc in S.run_scorer(fn, input=span.get("input"), output=span.get("output"),
                                   expected=span.get("expected"),
                                   metadata=span.get("metadata") or {}, span=span):
                if sc.name not in have:
                    new[sc.name] = sc.score
                    if sc.metadata:
                        details[sc.name] = sc.metadata
        if new:
            store.update_span_scores(span["id"], new, details)
            scored += 1
    return {"scored": scored, "sampled_out": skipped, "scorers": specs,
            "rows_without_output": len(blank)}


def _reads_output(fn) -> bool:
    try:
        return "output" in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return True
