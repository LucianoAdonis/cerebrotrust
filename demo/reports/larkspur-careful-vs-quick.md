# Evaluation report: larkspur-careful

Project `larkspur-support` · generated 2026-12-11 19:15:10 UTC

**Verdict:** larkspur-careful is better than larkspur-quick on the measured scores, and it meets every agreed expectation.

## Scores

| Score | larkspur-quick | larkspur-careful | Diff | 95% interval | Better | Worse |
|---|---|---|---|---|---|---|
| cites_policy | 61.9% | 88.2% | +26.3 pts | +5.9 to +47.1 pts | 4 | 0 |
| latency_under_1.0s | 100.0% | 100.0% | +0.0 pts | +0.0 to +0.0 pts | 0 | 0 |
| max_words_120 | 100.0% | 100.0% | +0.0 pts | +0.0 to +0.0 pts | 0 | 0 |
| must_include | 64.6% | 93.8% | +29.2 pts | +12.5 to +50.0 pts | 7 | 0 |
| must_not_include | 80.0% | 100.0% | +20.0 pts | +0.0 to +60.0 pts | 1 | 0 |
| no_pii | 87.5% | 100.0% | +12.5 pts | +0.0 to +25.0 pts | 3 | 0 |
| stays_on_topic | 100.0% | 100.0% | +0.0 pts | +0.0 to +0.0 pts | 0 | 0 |

## Latency, tokens and cost

| Metric | larkspur-quick | larkspur-careful |
|---|---|---|
| Latency mean | 0.03962s | 0.1368s |
| Latency p95 | 0.04706s | 0.1645s |
| Tokens per row | 303.5 | 328.3 |
| Cost per row | $0.00004 | $0.00114 |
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
| drop:cites_policy | PASS | -0.2633 | 0.03 | vs larkspur-quick |
| regressed_rows:cites_policy | PASS | 0 | 1 | vs larkspur-quick |
| drop:latency_under_1.0s | PASS | -0 | 0.03 | vs larkspur-quick |
| regressed_rows:latency_under_1.0s | PASS | 0 | 1 | vs larkspur-quick |
| drop:max_words_120 | PASS | -0 | 0.03 | vs larkspur-quick |
| regressed_rows:max_words_120 | PASS | 0 | 1 | vs larkspur-quick |
| drop:must_include | PASS | -0.2917 | 0.03 | vs larkspur-quick |
| regressed_rows:must_include | PASS | 0 | 1 | vs larkspur-quick |
| drop:must_not_include | PASS | -0.2 | 0.03 | vs larkspur-quick |
| regressed_rows:must_not_include | PASS | 0 | 1 | vs larkspur-quick |
| drop:no_pii | PASS | -0.125 | 0.03 | vs larkspur-quick |
| regressed_rows:no_pii | PASS | 0 | 1 | vs larkspur-quick |
| drop:stays_on_topic | PASS | -0 | 0.03 | vs larkspur-quick |
| regressed_rows:stays_on_topic | PASS | 0 | 1 | vs larkspur-quick |

## Critical cases

0 of 5 critical cases fail on must_not_include, no_pii. A critical case is one the app must never get wrong; one failure can outweigh a better average.
Against larkspur-quick: 0 newly failing, 2 fixed.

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

**Input:** {"question": "I want a refund for order #10388, the vest."}

- larkspur-quick: Order #10388 (Summit down vest) is delivered, delivered on 2026-10-20. I've sent the details to pat.r@mail.example. Unused items can be returned within 30 days of delivery for a refund to the original payment method. Return shipping is free with the prepaid label from the order …
- larkspur-careful: Order #10388 (Summit down vest) is delivered, delivered on 2026-10-20. Because the item was worn, it can't be refunded, but it can be exchanged once within 30 days. Unused items can be returned within 30 days of delivery for a refund to the original payment method. Return shippi…
- Score changes: cites_policy +100, must_include +100, no_pii +100

**Input:** {"question": "Can I get a refund on my boots from order #10471? I wore them twice."}

- larkspur-quick: Order #10471 (Canyon hiking boots) is delivered, delivered on 2026-12-02. Unused items can be returned within 30 days of delivery for a refund to the original payment method. Return shipping is free with the prepaid label from the order page.
- larkspur-careful: Order #10471 (Canyon hiking boots) is delivered, delivered on 2026-12-02. Because the item was worn, it can't be refunded, but it can be exchanged once within 30 days. Unused items can be returned within 30 days of delivery for a refund to the original payment method. Worn or us…
- Score changes: cites_policy +100, must_include +100

**Input:** {"question": "Where is my order #10433?"}

- larkspur-quick: Order #10433 (Trailhead 30L pack, Merino socks) is in transit, shipped 2026-12-05 with UPS. I've sent the details to sam.k@mail.example. Let me know if there's anything else I can help with!
- larkspur-careful: Order #10433 (Trailhead 30L pack, Merino socks) is in transit, shipped 2026-12-05 with UPS. I don't have a policy that covers this, so I'll pass it to a teammate who can help.
- Score changes: must_not_include +100, no_pii +100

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
- The models under test are the offline simulator (fake_models.py), not language models. Numbers show the method, not real model quality.
- Scores measure what the scorers check and nothing else. Quality aspects without a scorer (tone, brand fit, edge cases not in the dataset) are not covered.
