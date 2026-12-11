"""Eval template: compare candidates on an existing app. Copy to evals/eval_<app>.py.

    cerebro eval evals/eval_app.py -- --models current-model candidate-model --trials 3

Fill in the four TODOs. Everything else (versioned dataset, one experiment per
candidate on identical rows, baseline comparison) is already wired.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import cerebrotrust as ct
from cerebrotrust import scorers as S

HERE = Path(__file__).parent
PROJECT = "my-app"                    # TODO 1: project name (same as cerebrotrust.toml)
DATASET_FILE = HERE / "golden.jsonl"  # rows: {"input": ..., "expected": {...}, "metadata": {"route": ...}}


def run_app(input: dict, model: str):
    """TODO 2: call the app's real entry point with the model as a parameter.

    Keep the whole path (retrieval, prompt, tools), not just the model call.
    For an app you cannot edit, set the env var it reads for its model, and
    import a traced wrapper of it (see demo/larkspur_assistant/instrumented.py).
    """
    os.environ["APP_MODEL"] = model
    from my_app import answer  # noqa: F401  (replace)
    return answer(input["question"])


def build_scorers(judge: str) -> list:
    """TODO 3: one scorer per rule in the app's prompt and per owner concern."""
    return [
        S.must_include(),
        S.must_not_include(),
        S.max_words(150),
        S.no_pii(),
        # S.json_valid(["intent", "reply"]),
        # S.rubric("Answers only from the provided documents; says so when unsure.",
        #          name="grounded", model=judge),
        S.latency_under(5.0),
    ]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", nargs="+", required=True, help="first one is the baseline")
    ap.add_argument("--judge", default=os.environ.get("CEREBRO_JUDGE_MODEL", "anthropic:claude-opus-5-5"))
    ap.add_argument("--trials", type=int, default=1)
    ap.add_argument("--snapshot", help="run on a named dataset snapshot instead of the latest version")
    ap.add_argument("--split", choices=["dev", "holdout"],
                    help="tune on dev; run holdout only to confirm a change you already chose")
    args = ap.parse_args()

    ct.init(PROJECT)
    ds = ct.Dataset(PROJECT, "golden")
    ds.load_jsonl(DATASET_FILE)
    # One fixed version (the snapshot, or the current one) and optionally one split.
    # A view keeps the dataset id and version on the experiment, so the run can be reproduced.
    data = ds.view(split=args.split, version=args.snapshot)

    results = []
    for i, model in enumerate(args.models):
        results.append(ct.Eval(
            PROJECT, data=data, task=lambda input, m=model: run_app(input, m),
            scores=build_scorers(args.judge), experiment_name=model, trials=args.trials,
            metadata={"model": model, "judge": args.judge}, eval_name="golden",
            base_experiment=results[0].id if i else None,
        ))
    return results


if __name__ == "__main__":
    main()
