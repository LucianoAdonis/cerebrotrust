---
name: cerebrotrust-compare-models
description: "Use when someone asks whether to switch models, which of two or more models (or prompts, or settings) is better for their app, or whether a change made things better or worse. Builds a versioned dataset, turns the app's own rules into scorers, runs one experiment per candidate on identical rows, compares them row by row with confidence intervals, latency and cost, and states what the comparison cannot show."
---

# Compare two models (or prompts) on an existing app

The question is never "which model is smarter". It is "which candidate meets
**this app's** requirements, at what latency and cost, and where does each one
fail". Answer it with the same rows, the same scorers, and numbers you can defend.

## 1. Fix the task boundary

Decide what one row runs: usually the app's whole answer function (retrieval +
prompt + model), not the bare model. Comparing bare models hides retrieval and
prompt bugs that affect both. Make the model a parameter (env var or argument)
so nothing else changes between experiments.

## 2. Build the dataset (20-50 rows to start)

- Mix sources: real traffic (`cerebro datasets from-logs NAME --where "..."`),
  cases the owner names as important, and known failures.
- Cover every route/intent in proportion to traffic, plus the risky ones
  (refunds, personal data, off-topic, missing information). Tag each row with
  `metadata.route`.
- `expected` holds what must be checkable: `must_include` facts,
  `must_not_include` promises or data, or a reference `answer`.
- Tag the rows that must never go wrong (the owner's must-never list)
  with `"tags": ["critical"]`. They are counted on their own; see step 5.
- Load it with `Dataset.load_jsonl` (unchanged rows add no version) and
  snapshot it (`cerebro datasets snapshot NAME --snapshot v1`) before comparing.
- If you will iterate on prompts or settings, keep a held-out split:
  `cerebro datasets split NAME` shows it, `ds.view(split="dev")` is what you
  tune on, `ds.view(split="holdout")` is run once to confirm. A model swap
  with no tuning can run on the whole set.

## 3. Turn the app's rules into scorers

Read the system prompt and the owner's complaints. Each rule becomes a scorer:

| Rule in the prompt | Scorer |
|---|---|
| "Under N words" | `scorers.max_words(N)` |
| "Cite the policy" / required format | `scorers.regex_match(...)`, `scorers.json_valid(keys)` |
| "Never promise X" | `scorers.must_not_include([...])` |
| Must contain the right facts | `scorers.must_include()` with `expected.must_include` |
| No personal data in replies | `scorers.no_pii(allow=[...])` |
| Answer agrees with reference | `scorers.factuality(model=...)` (LLM judge) |
| Tone, helpfulness, policy judgement | `scorers.rubric("criteria", model=...)` (LLM judge) |
| Latency / cost budget | `scorers.latency_under(s)`, `scorers.cost_under(usd)` |

Prefer code scorers; use a judge only for what code cannot check. A scorer that
does not apply to a row returns `None` (it is skipped, not counted as 0).

**Calibrate every judge** before trusting it: run it on 10-20 rows, review the
same rows yourself (`cerebro review EXPERIMENT`), and compare. If they disagree
on more than a few rows, rewrite the criteria. Use a judge model at least as
capable as the models being judged, and never the candidate itself.

## 4. Run one experiment per candidate

Copy `playbooks/templates/eval_template.py`. Then:

```
cerebro eval evals/eval_app.py -- --models current-model candidate-model --trials 3
```

- Same dataset version for every candidate (the template does this).
- `trials >= 3` when the model is sampled, so variance is visible. The
  summary then gives each score `pass_at_k` (passed in at least one trial)
  and `pass_hat_k` (passed in every trial). For anything customer-facing,
  report pass^k: it is what a user who asks twice sees.
- The first model is the baseline; others are compared against it.
- If the work is done by people today, their recorded answers are a baseline
  too (`cerebro import-outputs`, see the expectations skill). Compare against
  it by name: a recorded run is never picked as an automatic baseline.

## 5. Read the comparison

`cerebro compare BASE CANDIDATE` gives, per score: means, rows better/worse,
and a 95% interval for the mean paired difference.

- An interval that contains 0 means "no detectable difference at this sample
  size". Say so; do not round it into a win. Each score carries
  `significant: true` only when its interval excludes 0, and `compare` prints
  "(within noise)" otherwise.
- Check **critical cases** before the average. `compare` lists any critical
  case the candidate newly fails. One of those vetoes a candidate that wins on
  every mean; report it first, not as a footnote.
- A grade of **tradeoff** means some scores improved and others regressed:
  name both.
- Read the 5 worst rows of the candidate (`compare` output or the viewer)
  before reporting. Numbers without examples are not believed, and should not be.
- Weigh latency p95 and cost per row next to quality.

## 6. Report

`cerebro report CANDIDATE --base BASE` writes Markdown and HTML with the
verdict, numbers, failure patterns, changed rows, method, and what the report
does not show. Keep that last section. Then check `cerebro gate CANDIDATE`
if expectations exist (see the `cerebrotrust-expectations` skill).

Worked example: `demo/evals/eval_larkspur.py` (two models, seven scorers, one judge).
Its result also shows why the task boundary matters: both models miss the same
facts on two rows because the app's keyword retrieval picks the wrong policy.
