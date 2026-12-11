---
name: cerebrotrust-shadow
description: "Use when an AI agent is ready to run on live cases without acting (shadow mode, parallel run, pilot) and someone needs to know whether it does as well as the current human or legacy process: captures shadow cases with what the current process actually did, scores the agent and the current process with the same scorers, compares them row by row, and reports where the agent is ahead, behind or unmeasured."
---

# Shadow mode: the agent and the current process, on the same rubric

Covers step 10 of the FDE method. The agent runs on live cases without acting;
SMEs and the scorers grade it and the current process side by side, so the
go-live decision compares like with like.

## 1. Capture shadow cases

Each case needs what the agent sees and what the current process did with it.

- Run the agent on live traffic with its actions switched off (tools in
  read-only or replay mode, see `cerebrotrust-replay`). Its traces land in the store.
- Collect what the current process produced for the same cases: the human's
  answer or decision, from the ticketing or case system.
- Freeze the cases into a dataset, and keep what the current process did in
  a separate file, one line per case, matched by the dataset record's `id`
  (or by its `input`):

```
cerebro datasets from-logs shadow-week1 \
    --where "created > CAST(strftime('%s','2026-12-01') AS REAL)"
cerebro datasets snapshot shadow-week1 --snapshot week1
```

```json
{"id": "<record id>", "output": "what the human answered", "latency_s": 540, "cost_usd": 4.10}
```

Leave `latency_s` or `cost_usd` out when they were not recorded. Unknown is
not zero.

A shadow week heavy on easy cases reports an accuracy production will never
see. Check the case mix against the baseline volumes from intake.

## 2. Score the agent

Run the agent's eval on the snapshot with the scorers that encode the
acceptance criteria (`cerebro eval eval_shadow.py`). Name the experiment, for
example `agent-shadow-week1`.

## 3. Score the current process with the same scorers

Import the recorded human answers as an experiment of their own, scored with
the **same scorers** as the agent's eval:

```
cerebro import-outputs human-answers.jsonl --dataset shadow-week1 --version week1 \
    --name human-week1 --source human --scorers must_include no_pii max_words:120
cerebro compare human-week1 agent-shadow-week1
cerebro report agent-shadow-week1 --base human-week1
```

When the scorers are rubrics or custom code, use Python:
`from cerebrotrust.baseline import import_outputs` then
`import_outputs("acme", ds, "human-answers.jsonl", scores=SAME_SCORERS, experiment_name="human-week1")`.
Lines match records by `id` first, then by `input`. The imported experiment
is never picked as an automatic baseline, so always compare by name.

- Cases with no recorded human answer are left out of the import and counted
  in its notes. They show up in the comparison as unmatched rows, not as human
  failures: report them as unmeasured.
- Recorded `latency_s` and `cost_usd` replace measured ones, so cycle time and
  cost per case compare directly. Where they were not recorded, use the handle
  times from intake and say so.
- Scores present on one side only are unmeasured for the other. Use the same
  scorers, or say which criteria went unmeasured.
- Read the critical cases separately: a critical case the agent gets wrong and
  the human got right blocks go-live whatever the averages say.

## 4. Have SMEs grade a sample of both

Code scorers and judges miss things SMEs catch. Pick a sample from both
experiments, hide which side produced each answer, and review with
`cerebro review EXPERIMENT --score-name sme_rating`. Large disagreement between
SMEs and a scorer is a scorer bug: fix it before reading the comparison.

## 5. Report

Lead with: on which criteria the agent is at or above the current process,
where it is behind, and which were unmeasured. Then critical errors, side by
side, and cost and cycle time against the intake baseline. Hand it to
`cerebrotrust-report` for the go-live (step 11) report.
