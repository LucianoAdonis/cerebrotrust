---
name: cerebrotrust-expectations
description: "Use when an AI app needs agreed success criteria: before a launch, a model switch, a pilot review, or when stakeholders disagree about whether the app is 'good enough'. Turns business outcomes into measurable checks (quality scores, safety, latency, cost, error rate, regression limits), records them in cerebrotrust.toml, measures the current baseline first, and wires `cerebro gate` into CI."
---

# Set expectations with the app owner

People argue about examples; they agree on numbers decided in advance. This
skill produces one file, `cerebrotrust.toml`, that says what "good enough"
means for this app, and a gate that checks it.

## 1. Start from outcomes, not metrics

Ask the owner (and whoever answers for the risk: support lead, legal, finance):

1. What does a good answer let the user do? (resolve without a human, get a correct number)
2. What must never happen? (wrong refund promise, personal data shown, unsafe advice)
3. How fast does it need to be for the channel? (chat widget, batch overnight)
4. What may it cost per request or per month?
5. What would make you roll back a change?

Write each answer as a sentence first. Use `playbooks/templates/expectations_worksheet.md`.

## 2. Map each sentence to a check

| Sentence | Check in `[expectations]` |
|---|---|
| "Answers contain the right facts" | `[expectations.scores] must_include = 0.85` |
| "Never promises refunds outside policy" | `must_not_include = 1.0` (a must-never is 1.0) |
| "Never shows personal data" | `no_pii = 1.0` |
| "Feels instant in chat" | `latency_p95_s = 3.0` |
| "Costs under a cent" | `cost_mean_usd = 0.01` |
| "Does not crash" | `max_error_rate = 0.0` |
| "A change must not make it worse" | `[expectations.regressions] max_score_drop = 0.03`, `max_regressed_rows = 2` |
| "Enough evidence to decide" | `min_rows = 20` distinct cases, not trial runs (more for rare-but-critical routes) |
| "These exact cases must never go wrong" | rows tagged `critical` + `[expectations.critical] max_errors = 0`, `scores = [...]` |
| "Asking again gives the same safe answer" | `[expectations.pass_hat_k] no_pii = 1.0` (needs `trials >= 2`) |

Every score named here must be produced by the eval's scorers; the gate
reports a missing score as unmeasured, not as passed. The same holds for the
critical check when no row is tagged `critical`, and for pass^k on a
one-trial run.

A must-never belongs in two places: as a mean threshold of 1.0 (so the rate
is visible) and as tagged critical rows (so a specific case that the owner
named can veto a release on its own).

## 3. Measure the baseline before agreeing on thresholds

Run the eval on the current production setup first (`cerebrotrust-compare-models`).
If people do the job today, score their answers on the same rows too:
`cerebro import-outputs team.jsonl --dataset NAME --name team --source "support team" --scorers ...`
(JSONL lines `{"id" or "input", "output", "latency_s", "cost_usd"}`; cases with
no answer are left out and counted, unrecorded time or cost stays unknown).
Set thresholds relative to that baseline: a target the current system already
fails needs a plan; a target far below it protects nothing. Show the owner the
baseline numbers and the five worst rows, then agree.

## 4. Write it down and wire the gate

- `cerebro init` writes a template; fill it in with the owner and commit it.
- `cerebro gate EXPERIMENT` prints PASS/FAIL/unmeasured per check and exits 1
  on any failure (`--strict` also fails unmeasured checks: use it in CI).
- In CI: `cerebro eval evals/... --gate --strict` on every change to prompts,
  model settings, retrieval, or the dataset. See `.github/workflows/ci.yml`.
- `cerebro gate EXPERIMENT --strict --base BASELINE --markdown gate.md` also
  writes the result for people: failed checks and critical cases first, then
  scores against the baseline and what the run does not show.
  `playbooks/templates/eval-gate.yml` posts it as one pull-request comment
  that is updated on every push, so reviewers see the gate without opening CI.

## 5. Revisit

Expectations change when the product changes. When the owner wants to move a
threshold, change the file in a reviewed commit with the reason in the
message. Never loosen a threshold to make a failing run pass without that
conversation.
