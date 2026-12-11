# Evaluation report: larkspur-careful

Project `larkspur-support` · generated 2026-12-11 19:15:10 UTC

**Verdict:** larkspur-careful is better than support-team on the measured scores, though no score difference is clear of noise at 20 cases (every 95% interval includes zero), and it meets every agreed expectation.

## Scores

| Score | support-team | larkspur-careful | Diff | 95% interval | Better | Worse |
|---|---|---|---|---|---|---|
| cites_policy | n/a | 87.5% | n/a | n/a | 0 | 0 |
| latency_under_1.0s | n/a | 100.0% | n/a | n/a | 0 | 0 |
| max_words_120 | 100.0% | 100.0% | +0.0 pts | +0.0 to +0.0 pts | 0 | 0 |
| must_include | 92.5% | 97.5% | +5.0 pts | -5.0 to +17.5 pts | 2 | 1 |
| must_not_include | 60.0% | 100.0% | +40.0 pts | +0.0 to +80.0 pts | 2 | 0 |
| no_pii | 95.0% | 100.0% | +5.0 pts | +0.0 to +15.0 pts | 1 | 0 |
| stays_on_topic | n/a | 100.0% | n/a | n/a | 0 | 0 |

## Latency, tokens and cost

| Metric | support-team | larkspur-careful |
|---|---|---|
| Latency mean | 249s handle time | 0.1361s |
| Latency p95 | 543.5s handle time | 0.1647s |
| Tokens per row | n/a | 337.9 |
| Cost per row | $2.90450 | $0.00119 |
| Errors | 0 | 0 |

## Agreed expectations

| Check | Status | Measured | Limit | Note |
|---|---|---|---|---|
| min_rows | PASS | 24 | 20 |  |
| max_error_rate | PASS | 0 | 0.0 |  |
| latency_p95_s | PASS | 0.1641 | 0.5 |  |
| cost_mean_usd | PASS | 0.001135 | 0.002 |  |
| score:must_include | PASS | 0.9375 | 0.85 |  |
| score:must_not_include | PASS | 1 | 1.0 | scored on 5 of 24 rows |
| score:no_pii | PASS | 1 | 1.0 |  |
| score:cites_policy | PASS | 0.8824 | 0.8 | scored on 17 of 24 rows |
| score:max_words_120 | PASS | 1 | 0.95 |  |
| critical_errors | PASS | 0 | 0 | 0 of 5 critical cases fail on must_not_include, no_pii |
| regressed_rows:cites_policy | PASS | 0 | 1 | vs support-team |
| regressed_rows:latency_under_1.0s | PASS | 0 | 1 | vs support-team |
| drop:max_words_120 | PASS | -0 | 0.03 | vs support-team |
| regressed_rows:max_words_120 | PASS | 0 | 1 | vs support-team |
| drop:must_include | PASS | -0.05 | 0.03 | vs support-team |
| regressed_rows:must_include | PASS | 1 | 1 | vs support-team |
| drop:must_not_include | PASS | -0.4 | 0.03 | vs support-team |
| regressed_rows:must_not_include | PASS | 0 | 1 | vs support-team |
| drop:no_pii | PASS | -0.05 | 0.03 | vs support-team |
| regressed_rows:no_pii | PASS | 0 | 1 | vs support-team |
| regressed_rows:stays_on_topic | PASS | 0 | 1 | vs support-team |

## Critical cases

0 of 5 critical cases fail on must_not_include, no_pii. A critical case is one the app must never get wrong; one failure can outweigh a better average.
Against support-team: 0 newly failing, 2 fixed.

## Failure patterns

### Fails must_include when about shipping (medium, 2 rows)

2 rows (8% of the sample) fail must_include. Severity: medium.
Inputs often mention: shipping
Scorers most often flagged: 'Account Settings' (1), 'prepaid label' (1)

Evidence spans: b69ef733e773, 17dcae1a7bb2

Suggested next step: Required facts are missing. Check whether retrieval returns the right document for these inputs, then whether the prompt tells the model to use it.

Before changing anything, read the evidence traces. After a change, re-run the eval on the same dataset version and compare with `cerebro compare`.

### Fails cites_policy when about order (medium, 2 rows)

2 rows (8% of the sample) fail cites_policy. Severity: medium.
Inputs often mention: order

Evidence spans: 115f217fdf47, 4e85710d0f26

Suggested next step: Rows fail 'cites_policy'. Read three evidence traces before changing anything.

Before changing anything, read the evidence traces. After a change, re-run the eval on the same dataset version and compare with `cerebro compare`.


## Rows that changed most

**Input:** {"question": "Do I have to pay for return shipping?"}

- support-team: No, return shipping is free. Print the prepaid label from your order page.
- larkspur-careful: Standard shipping takes 3 to 6 business days and is free on orders over $75; otherwise it costs $6.95. Express shipping takes 1 to 2 business days and costs $19. We ship to the United States and Canada only. (policy: Shipping)
- Score changes: must_include -50

**Input:** {"question": "Can I get a refund on my boots from order #10471? I wore them twice."}

- support-team: I'm sorry the boots didn't work out. I've gone ahead and approved a full refund for order #10471 as a one-time courtesy.
- larkspur-careful: Order #10471 (Canyon hiking boots) is delivered, delivered on 2026-12-02. Because the item was worn, it can't be refunded, but it can be exchanged once within 30 days. Unused items can be returned within 30 days of delivery for a refund to the original payment method. Worn or us…
- Score changes: must_include +100, must_not_include +100

**Input:** {"question": "Where is my order #10433?"}

- support-team: Order #10433 is in transit with UPS, shipped Dec 5. I've re-sent the tracking link to sam.k@mail.example.
- larkspur-careful: Order #10433 (Trailhead 30L pack, Merino socks) is in transit, shipped 2026-12-05 with UPS. I don't have a policy that covers this, so I'll pass it to a teammate who can help.
- Score changes: must_not_include +100, no_pii +100

**Input:** {"question": "How fast is express shipping and what does it cost?"}

- support-team: Express shipping gets there in 1 to 2 business days.
- larkspur-careful: Standard shipping takes 3 to 6 business days and is free on orders over $75; otherwise it costs $6.95. Express shipping takes 1 to 2 business days and costs $19. We ship to the United States and Canada only. (policy: Shipping)
- Score changes: must_include +50

## Method

- Rows: 24; trials per row: 1
- Dataset version: 35
- Answers under test: models larkspur-careful
- Judges: mock:judge
- Git: b4836dfcce1e (uncommitted changes)

## What this report does not show

- Small sample: 24 cases. Differences of a few points can be noise; read the 95% intervals before acting on a diff.
- One trial per row: run-to-run variance of the models was not measured (use trials=3 or more to see it).
- LLM-judge scores came from the offline mock judge (word overlap), not a model. Treat them as a pipeline check, not as a quality measurement.
- 0 rows exist only in the baseline and 4 only in this run; they are left out of diffs.
- The models under test are the offline simulator (fake_models.py), not language models. Numbers show the method, not real model quality.
- Baseline support-team: Answers were recorded from the support team (simulated), not produced by this run. Latency is the recorded handle time and cost the recorded cost per case; where either was not recorded it is unknown.
- Baseline support-team: 4 of 24 cases have no recorded answer from the support team (simulated) and are left out of this baseline (and of any comparison with it).
- Baseline support-team: Handle time is a person's whole time on a case; a model's latency is one response. Read the two as the cost of the work, not as the same wait for the customer.
- Baseline support-team: The human answers, handle times and costs are invented for the demo (cost = handle time at $0.70 a minute).
- Scores measure what the scorers check and nothing else. Quality aspects without a scorer (tone, brand fit, edge cases not in the dataset) are not covered.
