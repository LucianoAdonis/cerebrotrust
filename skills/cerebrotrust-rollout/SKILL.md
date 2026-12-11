---
name: cerebrotrust-rollout
description: "Use when an AI agent is going live or is already live and needs a rollout plan, a rollback trigger, ongoing quality monitoring, or a safe way to take a model upgrade or prompt change: turns the rollback condition into a `cerebro watch` check on live metrics, schedules it, and keeps a regression gate in CI so every change, including a new model, is an experiment against the locked set."
---

# Roll out, watch, and maintain

Covers steps 12 and 13 of the FDE method. The rollback trigger is an alert on
a live metric decided in advance, not a judgment call made during an incident.
Maintenance means every change goes through the same gate the go-live did.

## 1. Plan the phases (step 12)

Write down, with the owner:

- **Phases:** who gets the agent first (a team, a share of traffic, one case
  type), and what moves it to the next phase.
- **Human review that eases:** start with review of every output, then a
  sample, with the sample rate tied to the watch results, not the calendar.
- **The rollback trigger:** the live metrics and limits that undo the phase.
  Take them from the acceptance criteria; critical errors get a limit of zero.
- **Who acts:** the person paged, and the switch they flip. `cerebro watch`
  only signals; it never rolls anything back itself.

## 2. Encode the trigger

In `cerebrotrust.toml`, with the same keys as `[expectations]`:

```toml
[online]                 # what `cerebro score-logs` applies to live traffic
scorers = ["no_pii", "not_refused", "max_words:120"]
sample_rate = 1.0

[watch]
window = "1h"            # how far back each check looks
min_rows = 30            # fewer live cases: every check is unmeasured, not failed
max_error_rate = 0.02
latency_p95_s = 6.0
cost_mean_usd = 0.02
webhook = "https://hooks.example.com/..."   # optional, POSTed when a check fails

[watch.scores]
no_pii = 1.0
not_refused = 0.95
```

Pick `min_rows` so a window holds enough cases to mean something. A quiet
hour is reported as unmeasured, which is neither healthy nor a rollback.

## 3. Schedule it

```
*/15 * * * *  cd /srv/acme && cerebro score-logs && cerebro watch || page-oncall
```

Exit 0 is healthy, 1 is the rollback trigger. Add `--strict` where an
unmeasured window must also page someone (a channel that should never go quiet).
`cerebro watch --json` gives the checks to whatever dashboard the team uses.

Judges in `[online]` cost a model call per scored log: set `sample_rate`
before turning them on for all traffic.

## 4. Maintain (step 13)

- **A named owner** for the agent, written in the README next to the config.
- **Sampled QA:** a weekly `cerebro review` of live outputs, fed back into the
  golden set when a reviewer finds a new failure (`cerebrotrust-investigate`).
- **Regression gate in CI** on every prompt, tool or model change:
  `cerebro eval evals/eval_acme.py --gate --strict` against the locked golden set.
- **A model upgrade is one more experiment.** Run it on the same snapshot,
  compare with `cerebrotrust-compare-models`, gate it, then roll it out in
  phases with the same watch, as if it were a new agent.
- **Drift and cost:** keep `cost_mean_usd` and the score limits in `[watch]`;
  re-baseline (`cerebrotrust-intake`, step 4) when the business process changes.
- **Instructions in step with the SOP:** when the SOP changes, the system
  prompt, the scorers and the golden set change in the same pull request.
