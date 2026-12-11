# FDE engagement playbook: measuring and improving a customer's AI app

For forward deployed engineers who join a customer team that already has an
AI app in use (an assistant, an agent, a RAG service, a batch pipeline) and
needs to know how good it is, whether a change helps, and what to fix first.
Each step names its Cerebrotrust skill (for an agent) and commands (for you).

The arc: **see it, agree what good means, measure, compare, fix, hand off.**
Expect step 1 in the first days, steps 2-4 in the first two weeks, and the
rest as an ongoing loop the customer team owns.

## 0. Before touching anything

- Get read access to the code, the system prompt, and a sample of real traffic.
- Ask where data may live and what may be stored. Write the answer down.
- Find the owner: the person who decides whether a change ships.
- Agree that you will not change production behaviour without that person.
- If the job is a new agent rather than an app already in use, start one step
  earlier: `cerebro intake new` / `cerebro intake score` (skill: `cerebrotrust-intake`).

## 1. See it: instrument the app (skill: `cerebrotrust-instrument`)

Pick the least invasive recorder: the proxy if the endpoint is configurable,
HTTP auto-patch or the SDK wrapper if you can import or lightly touch the code.
Add step spans (retrieval, tools) where failures could hide.

```
cerebro proxy --project acme --port 8788           # approach A
cerebro serve                                       # look at traces with the owner
```

Deliverable: the owner has clicked through real traces with you and agrees
they show what the app does. Also often the first finding: a retrieval step
returning nothing, a prompt nobody has read in months, a retry loop.

## 2. Agree what good means (skill: `cerebrotrust-expectations`)

Run the worksheet (`templates/expectations_worksheet.md`) with the owner and
the risk owner. Turn sentences into checks in `cerebrotrust.toml`. Must-nevers
are 1.0. Measure the baseline before agreeing on the other thresholds.

Deliverable: a committed `cerebrotrust.toml` the owner signed off on.

## 3. Measure: build the dataset and the eval (skill: `cerebrotrust-compare-models`)

20-50 rows to start, from real traffic plus the cases the owner worries
about, tagged by route. Scorers come from the rules in the prompt. Judges are
calibrated against your own review on 10-20 rows.

```
cerebro datasets from-logs golden --where "json_extract(metadata,'$.route') = 'refunds'"
cerebro datasets snapshot golden --snapshot v1
cerebro datasets split golden            # ~20% held out by record id; tune on dev only
cerebro eval evals/eval_app.py -- --models current-model
cerebro gate current-model
```

If people do this job today, collect their answers to the same rows (with
handle time and cost per case) and score them as a baseline too:
`cerebro import-outputs team.jsonl --dataset golden --name support-team --scorers ...`.
The target is the current process, not zero.

Deliverable: the baseline experiment, a gate result, and the worst rows,
shown to the owner. This is usually where expectations get their real numbers.

## 4. Compare: candidates against the baseline (skill: `cerebrotrust-compare-models`)

Same rows, same scorers, one experiment per candidate (model, prompt,
retrieval setting). Three trials if the model samples. Read intervals before
claiming a difference, and read the worst rows of each candidate.

```
cerebro eval evals/eval_app.py -- --models current-model candidate-a candidate-b --trials 3
cerebro compare current-model candidate-a
cerebro report candidate-a --base current-model
```

Deliverable: a report with a verdict, numbers, evidence and gaps, plus a
cover note (`templates/report_cover_note.md`) asking for a decision.

## 5. Fix: investigate failures (skill: `cerebrotrust-investigate`)

Score production logs online, find patterns, read evidence, place the fault in
one module, add the failing rows to a regression dataset, change one thing,
prove it with before/after. Traces propose, experiments decide, the owner adopts.

```
cerebro score-logs
cerebro patterns
cerebro patterns --experiment candidate-a
```

## 6. Hand off: make it the team's loop (skill: `cerebrotrust-report`)

- CI: `cerebro eval ... --gate --strict` on every prompt, model, retrieval or
  dataset change, with the result posted on the pull request
  (`templates/eval-gate.yml`).
- Online scoring on a schedule, patterns reviewed weekly.
- The dataset grows from flagged production rows, with expected answers
  written by the team.
- A recurring report goes to the owner.

Deliverable: the team runs the loop without you. That is the measure of the
engagement.

## Anti-patterns

- Comparing bare models when the app's retrieval or prompt is the problem.
- Declaring a winner on 15 rows, one trial, and an interval that contains 0.
- Declaring a winner on the average when it newly fails a critical case.
- Hillclimbing on the whole dataset, so nothing is left to confirm the fix on.
- Using the candidate model as its own judge, or an uncalibrated judge.
- Copying production outputs into `expected` without review.
- Loosening a threshold to make a run pass without the owner.
- Deleting the "what this report does not show" section.
