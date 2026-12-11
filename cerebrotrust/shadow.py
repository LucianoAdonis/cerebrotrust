"""Shadow mode: score the current (human) process and the agent on the same rubric.

FDE method step 10 runs the agent on live cases without letting it act, and
grades it and the current process side by side. In Cerebrotrust that is two
experiments over the same rows:

1. Capture shadow cases into a dataset. Each record holds the case as
   ``input`` and what the current process actually produced in
   ``metadata[field]`` (default ``human_output``). ``cerebro datasets
   from-logs`` plus a JSONL of the human answers is the usual route.
2. Run the agent on that dataset with your eval (``cerebro eval``), with the
   scorers that encode the acceptance criteria.
3. Run :func:`human_baseline` (or ``cerebro shadow``) with the **same
   scorers**. It scores the recorded human answers as an experiment of their
   own, so ``cerebro compare``, reports and gates work on it unchanged.

Rows without a human answer are left out and counted, not scored as failures:
an unmeasured case is not a human mistake. Latency and cost of the human
experiment are those of reading a field, not of the human process, and the
experiment's notes say so, so reports list it under what they do not show.
"""

from __future__ import annotations

import sys
from typing import Any, Callable

from .datasets import Dataset, load_records
from .evals import Eval, ExperimentResult, compare
from .store import Store, get_store

HUMAN_NOTE = ("The human baseline's outputs are recorded answers of the current process; "
              "its latency and cost are not measured.")


def human_baseline(project: str, data: Any, scores: list[Callable], field: str = "human_output",
                   experiment_name: str = "human-baseline", store: Store | None = None,
                   quiet: bool = False) -> tuple[ExperimentResult, dict]:
    """Score recorded human answers as an experiment. Returns (result, coverage)."""
    store = store or get_store()
    records = load_records(data)
    have = [r for r in records if (r.get("metadata") or {}).get(field) not in (None, "")]
    coverage = {"cases": len(records), "with_human_answer": len(have),
                "left_out": len(records) - len(have), "field": field}
    if not have:
        raise ValueError(f"no record has metadata.{field}; nothing to score")
    notes = [HUMAN_NOTE]
    if coverage["left_out"]:
        notes.append(f"{coverage['left_out']} of {len(records)} cases had no recorded human "
                     f"answer and are not in the human baseline.")
    source = data if isinstance(data, Dataset) and not coverage["left_out"] else have
    result = Eval(project, source, task=lambda _input, metadata: metadata.get(field),
                  scores=scores, experiment_name=experiment_name,
                  metadata={"kind": "human_baseline", "human_field": field, "notes": notes,
                            "coverage": coverage},
                  eval_name=f"human-baseline:{field}", store=store, max_concurrency=1,
                  quiet=True)
    # Reading a field takes no time and calls no model: those numbers are not the
    # human process's latency or cost, so the stored summary says unknown.
    summary = dict(result.summary)
    summary["metrics"] = {k: (None if k.startswith(("latency", "cost")) else v)
                          for k, v in (summary.get("metrics") or {}).items()}
    store.set_experiment_summary(result.id, summary)
    result.summary.update(summary)
    if not quiet:
        print(f"human baseline {result.name}: {coverage['with_human_answer']} of "
              f"{coverage['cases']} cases scored", file=sys.stderr)
    return result, coverage


def side_by_side(store: Store, human_ref: str, agent_ref: str) -> dict:
    """Compare the agent to the human baseline and say what the comparison can carry."""
    c = compare(store, human_ref, agent_ref)
    base_metrics = c.get("metrics", {}).get("base") or {}
    for k in list(base_metrics):
        if k.startswith(("latency", "cost")):
            base_metrics[k] = None  # not the human process's numbers
    human = store.get_experiment(human_ref) or {}
    agent = store.get_experiment(agent_ref) or {}
    hs = set(((human.get("summary") or {}).get("scores") or {}))
    as_ = set(((agent.get("summary") or {}).get("scores") or {}))
    at_or_above = [n for n, s in c["scores"].items()
                   if s.get("base") is not None and s.get("comparison") is not None
                   and s["comparison"] >= s["base"] - 1e-12]
    return {
        "comparison": c,
        "shared_scores": sorted(hs & as_),
        "only_human": sorted(hs - as_),
        "only_agent": sorted(as_ - hs),
        "agent_at_or_above_human": sorted(at_or_above),
        "caveats": [HUMAN_NOTE] + (
            ["Scores present on one side only are unmeasured for the other; use the same "
             "scorers on both."] if hs ^ as_ else []),
    }
