# Expectations worksheet

Fill this in with the app owner and whoever answers for the risk. One row per
sentence. Then copy the "Check" column into `cerebrotrust.toml`.

App: ______________________  Owner: ______________________  Date: __________

| # | Outcome, in the owner's words | Must-never? | Check (`cerebrotrust.toml`) | Scorer that measures it | Baseline today | Agreed threshold |
|---|---|---|---|---|---|---|
| 1 | "Customers get the right answer about returns" | no | `scores.must_include` | `must_include` (dataset facts) | | |
| 2 | "It never promises a refund outside policy" | yes | `scores.must_not_include = 1.0` | `must_not_include` | | 1.0 |
| 3 | "It never shows someone's personal data" | yes | `scores.no_pii = 1.0` | `no_pii` | | 1.0 |
| 4 | "Replies feel instant in the chat widget" | no | `latency_p95_s` | trace latency | | |
| 5 | "It costs less than ___ per conversation" | no | `cost_mean_usd` | trace cost | | |
| 6 | "A change never makes it noticeably worse" | no | `regressions.max_score_drop` | experiment comparison | n/a | |
| 7 | "None of these specific cases may ever go wrong" | yes | `critical.max_errors = 0` | rows tagged `critical` | | 0 |
| 8 | "Asking twice gives the same safe answer" | yes | `pass_hat_k.<score>` | the same scorer over 3+ trials | | |
| 9 | | | | | | |

Questions to ask:

- Which routes or customers matter most if they go wrong? (They need more rows in the dataset.)
- Which exact cases must never fail? Write each one as a dataset row tagged `critical`;
  a model that wins on average and fails one of them does not ship.
- Who reviews judge-scored criteria before we trust the judge?
- What happens when the gate fails: block the deploy, or alert a person?
- When do we revisit these numbers?

Sign-off: the owner agrees that a run passing these checks is good enough to ship,
and that a run failing them is not, until this sheet changes.
