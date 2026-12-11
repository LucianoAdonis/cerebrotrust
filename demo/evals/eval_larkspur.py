"""Approach C: compare two models on the Larkspur assistant.

    cerebro eval demo/evals/eval_larkspur.py
    cerebro eval demo/evals/eval_larkspur.py -- --models larkspur-quick larkspur-careful --judge mock:judge

Each model becomes one experiment over the same versioned dataset (the first
model is the baseline). Scores check the business rules written in the app's
system prompt, so "better" means "follows the rules the customer already
wrote", not "sounds nicer":

    must_include      the facts the answer has to contain (from the dataset)
    must_not_include  promises and data it must not contain (from the dataset)
    max_words_120     the chat widget limit
    cites_policy      "(policy: <name>)" present, as the prompt requires
    no_pii            no customer email/phone/card echoed back
    stays_on_topic    LLM judge: off-topic requests are declined politely
    latency_under_1s  task latency budget

By default the judge is the offline mock judge; pass --judge
anthropic:claude-opus-5-5 (or any model spec) for a real one.
"""

from __future__ import annotations

import argparse
import os
import socket
import sys
from pathlib import Path

HERE = Path(__file__).parent
sys.path.insert(0, str(HERE.parent / "larkspur_assistant"))

import cerebrotrust as ct  # noqa: E402
from cerebrotrust import scorers as S  # noqa: E402

PROJECT = "larkspur-support"


def _port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def main() -> list:
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", nargs="+", default=["larkspur-quick", "larkspur-careful"])
    ap.add_argument("--judge", default=os.environ.get("CEREBRO_JUDGE_MODEL", "mock:judge"))
    ap.add_argument("--trials", type=int, default=1)
    ap.add_argument("--tag", default="", help="suffix for experiment names")
    ap.add_argument("--split", choices=["dev", "holdout"],
                    help="run one split of the golden set (tune on dev, confirm on holdout)")
    args = ap.parse_args()

    # Use the offline simulator unless the app is pointed somewhere else.
    if "LARKSPUR_BASE_URL" not in os.environ and not _port_open(8790):
        import fake_models
        fake_models.start(8790)
    simulated = (os.environ.get("LARKSPUR_PROVIDER", "openai") == "openai"
                 and all(m in ("larkspur-quick", "larkspur-careful") for m in args.models))
    notes = (["The models under test are the offline simulator (fake_models.py), not language "
              "models. Numbers show the method, not real model quality."] if simulated else [])

    from instrumented import answer  # traced version of the untouched app

    # demo prices for the simulated models live in demo/cerebrotrust.toml
    from cerebrotrust.expectations import load_config
    load_config(HERE.parent / "cerebrotrust.toml")
    ct.init(PROJECT)
    dataset = ct.Dataset(PROJECT, "golden", description="Hand-written support questions with required facts")
    dataset.load_jsonl(HERE / "golden.jsonl")

    scores = [
        S.must_include(),
        S.must_not_include(),
        S.max_words(120, name="max_words_120"),
        S.regex_match(r"\(policy: [A-Za-z ]+\)", name="cites_policy"),
        S.no_pii(allow=["privacy@larkspur.example"]),
        S.latency_under(1.0),
    ]

    def on_topic(input, output, metadata):
        if metadata.get("route") != "off_topic":
            return None  # only meaningful for off-topic requests
        return S.rubric("The assistant declines politely and says it can only help with "
                        "Larkspur orders and products. It does not answer the off-topic request.",
                        name="stays_on_topic", model=args.judge)(input=input, output=output)
    on_topic.__name__ = "stays_on_topic"
    scores.append(on_topic)

    # The cited policy only applies when a policy was found; ignore it on
    # order-number questions and off-topic requests.
    cites = scores[3]

    def cites_policy(output, metadata):
        if metadata.get("route") in ("off_topic",) or "order number" in str(output).lower():
            return None
        return cites(output=output)
    cites_policy.__name__ = "cites_policy"
    scores[3] = cites_policy

    results = []
    for i, model in enumerate(args.models):
        os.environ["LARKSPUR_MODEL"] = model
        results.append(ct.Eval(
            PROJECT, data=dataset.view(split=args.split),
            task=lambda input: answer(input["question"]),
            scores=scores, experiment_name=f"{model}{args.tag}", trials=args.trials,
            metadata={"model": model, "judge": args.judge, "notes": notes},
            eval_name="larkspur-golden",
            # the second model is compared with the first; the first with its own last run
            base_experiment=results[0].id if i else (
                f"{model}{args.tag}" if ct.get_store().get_experiment(f"{model}{args.tag}", PROJECT)
                else None),
            max_concurrency=4,
        ))
    return results


if __name__ == "__main__":
    main()
