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
- Build one dataset where each record has the case as `input` and the human
  result in `metadata.human_output` (any field works, pass `--field`):

```
cerebro datasets from-logs shadow-raw \
    --where "created > CAST(strftime('%s','2026-12-01') AS REAL)"
cerebro datasets export shadow-raw --file shadow.jsonl
# add metadata.human_output to each line, joined on the case id
cerebro datasets add-jsonl shadow-week1 --file shadow.jsonl
cerebro datasets snapshot shadow-week1 --snapshot week1
```

A shadow week heavy on easy cases reports an accuracy production will never
see. Check the case mix against the baseline volumes from intake.

## 2. Score the agent

Run the agent's eval on the snapshot with the scorers that encode the
acceptance criteria (`cerebro eval eval_shadow.py`). Name the experiment, for
example `agent-shadow-week1`.

## 3. Score the current process with the same scorers

```
cerebro shadow shadow-week1 --scorers must_include no_pii max_words:120 \
    --name human-week1 --agent agent-shadow-week1
```

Or in Python, when scorers are rubrics or custom code:

```python
from cerebrotrust.shadow import human_baseline, side_by_side
human, coverage = human_baseline("acme", ds, scores=SAME_SCORERS, experiment_name="human-week1")
```

This scores the recorded human answers as an experiment of their own, so
`cerebro compare human-week1 agent-shadow-week1`, reports and gates all work.

- Cases with no recorded human answer are left out and counted (`coverage`),
  not scored as human failures.
- The human experiment's latency and cost are not the human's; its notes say
  so and reports list it under what they do not show. Use the handle times
  from intake for the time and cost comparison.
- Scores present on one side only are unmeasured for the other. Use the same
  scorers, or say which criteria went unmeasured.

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
