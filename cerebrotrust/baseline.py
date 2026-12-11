"""Baselines from recorded answers: score what people (or the current system) did.

Before an agent replaces a process, someone already does the job: support
agents answer tickets, analysts code invoices. Their answers are the baseline
the agent has to beat, and they should be measured in the same units: the
same dataset rows, the same scorers, handle time and cost per case.

    from cerebrotrust.baseline import import_outputs

    import_outputs("acme", ds, "human_answers.jsonl",
                   scores=[S.must_include(), S.no_pii()],
                   experiment_name="human-baseline", source="support agents")

Each line of the outputs file is one recorded answer:

    {"id": "<dataset record id>", "output": "...", "latency_s": 420, "cost_usd": 3.10}

``id`` may be replaced by ``input`` (matched by the same hash datasets use).
``latency_s`` is the handle time and ``cost_usd`` the loaded cost of the case;
leave either out when it was not recorded, and it is reported as unknown.

The result is an ordinary experiment: ``compare``, ``report`` and ``gate``
work on it unchanged, so a model run can be compared with the human baseline
row by row, critical cases included. Rows with no recorded answer are left
out of the experiment (and said so in its notes), never scored as failures.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from .datasets import Dataset, DatasetView, load_records, stable_key
from .evals import Eval, ExperimentResult, Recorded
from .store import Store


def load_outputs(outputs: str | Path | list[dict]) -> list[dict]:
    if isinstance(outputs, (str, Path)):
        with open(outputs, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    return list(outputs)


class _Covered(DatasetView):
    """The rows of a dataset view that have a recorded answer; keeps id and version."""

    def __init__(self, view: DatasetView, keep: Callable[[dict], bool]):
        super().__init__(view.dataset, view.version, view.split, view.holdout)
        self._keep = keep

    def records(self) -> list[dict]:
        return [r for r in super().records() if self._keep(r)]


def import_outputs(project: str, data: Any, outputs: str | Path | list[dict],
                   scores: list[Callable] | None = None,
                   experiment_name: str = "human-baseline", source: str = "human",
                   eval_name: str | None = None, store: Store | None = None,
                   quiet: bool = False, notes: list[str] | None = None) -> ExperimentResult:
    """Score recorded answers against ``data`` and store them as an experiment.

    ``data`` is what a model run would use (a Dataset, a view of one, or a
    list of records). ``eval_name`` defaults to ``recorded:<dataset name>`` so
    a later model run does not silently pick the human baseline as its own
    automatic baseline: compare against it by name.
    """
    recorded = load_outputs(outputs)
    by_id = {str(o["id"]): o for o in recorded if o.get("id") is not None}
    by_input = {stable_key(o["input"]): o for o in recorded if "input" in o}
    for o in recorded:
        if "output" not in o:
            raise ValueError(f"recorded answer without 'output': {json.dumps(o)[:120]}")

    def find(record: dict) -> dict | None:
        if record.get("id") is not None and str(record["id"]) in by_id:
            return by_id[str(record["id"])]
        return by_input.get(stable_key(record.get("input")))

    if isinstance(data, Dataset):
        data = data.view()
    all_records = load_records(data)
    answer_for = {stable_key(r.get("input")): find(r) for r in all_records}
    covered = sum(1 for a in answer_for.values() if a is not None)
    if not covered:
        raise ValueError("none of the recorded answers matches a record of the data "
                         "(match by dataset record id, or by an identical input)")
    keep = lambda r: answer_for.get(stable_key(r.get("input"))) is not None  # noqa: E731
    subset = (_Covered(data, keep) if isinstance(data, DatasetView)
              else [r for r in all_records if keep(r)])

    def task(input: Any) -> Recorded:
        a = answer_for[stable_key(input)]
        return Recorded(a["output"], a.get("latency_s"), a.get("cost_usd"))

    missing = len(all_records) - covered
    md_notes = [f"Answers were recorded from {source}, not produced by this run. Latency is the "
                "recorded handle time and cost the recorded cost per case; where either was not "
                "recorded it is unknown."]
    if missing:
        md_notes.append(f"{missing} of {len(all_records)} cases have no recorded answer from "
                        f"{source} and are left out of this baseline (and of any comparison with it).")
    if not any(a is not None and a.get("latency_s") is not None for a in answer_for.values()):
        md_notes.append("No handle time was recorded, so latency is not compared.")
    else:
        md_notes.append("Handle time is a person's whole time on a case; a model's latency is one "
                        "response. Read the two as the cost of the work, not as the same wait for "
                        "the customer.")
    name = eval_name or f"recorded:{getattr(data, 'name', None) or project}"
    return Eval(project, subset, task, scores=scores, experiment_name=experiment_name,
                metadata={"recorded": True, "source": source, "notes": md_notes + (notes or [])},
                trials=1, max_concurrency=1, store=store, quiet=quiet, eval_name=name)
