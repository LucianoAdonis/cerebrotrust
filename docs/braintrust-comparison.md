# Cerebrotrust and Braintrust: what is covered, what is not

Braintrust is the functional reference for this project. Cerebrotrust is
original code that reproduces the *workflow* (trace, score, compare, find
patterns, gate) in one local-first repository aimed at forward deployed
engineers working inside a customer's app. It is not a hosted platform and
does not claim to be one.

Braintrust facts below come from its public docs (docs.braintrust.dev),
read on 2026-12-09: the tracing, evaluation, comparison, datasets, Loop,
patterns, SQL and CI pages. Pages not read are marked.

## Feature by feature

| Area | Braintrust (per its docs) | Cerebrotrust today | Status |
|---|---|---|---|
| Trace model | Traces as span trees with input, output, duration, tokens, cost | Same shape: `spans` table with input, output, expected, metadata, metrics, scores, tags, error; nesting via context vars | Covered |
| Instrumenting apps | SDK wrappers and integrations per language | SDK wrapper (Anthropic, OpenAI-compatible), `@traced`, HTTP auto-patch (urllib, httpx), **recording proxy for any language**, JS collector SDK, `/v1/spans` ingest | Covered, different emphasis: zero-code proxy first |
| Storage / query engine | Brainstore database; SQL (and legacy BTQL) over traces, experiments, datasets; hosted queries time out at 30 s | One SQLite file (WAL), JSON columns, read-only SQL with `json_extract`/`json_each` | Covered at small scale. No columnar engine, no full-text `MATCH` index, single machine |
| Experiments | `Eval(name, {data, task, scores})`, immutable experiment per run, trials, concurrency | `Eval(project, data, task, scores, trials, max_concurrency)`, experiment per run with git info and dataset version | Covered |
| Comparison | Baseline (explicit or latest on branch), rows aligned by input or a comparison key, per-row deltas, improvements/regressions counts, comparison grade (improvement, regression, tradeoff, tie) | Baseline (explicit or previous run of the same eval), rows aligned by dataset id or input hash (custom `key=`), per-score improvements/regressions, **paired-bootstrap 95% interval**, grade improvement/regression/tradeoff/tie | Covered; grade here is computed on score means plus errors, not latency/cost |
| Pairwise / human review | Pairwise human preference; categorical, slider and free-text human scores | `scorers.pairwise` (LLM judge, order-swapped), `cerebro review` in the terminal, Good/Bad + comment in the viewer, `feedback` table | Partial: no multi-reviewer aggregation UI |
| Scorers | Code scorers and LLM-as-judge (autoevals, e.g. Factuality); classifiers return labels | Code scorers (exact, similarity, must_include, must_not_include, regex, max_words, json_valid, no_pii, not_refused, no_overpromise, no_planted_instructions, same_language, latency, cost), LLM judges (factuality, rubric, pairwise) with injection-safe delimiting, offline mock judge for CI | Covered for the common cases; no label-classifier type, smaller library |
| Datasets | Rows with id, input, expected, metadata, tags; transaction-based versions (`_xact_id`); named snapshots; restore; add from logs | Same row shape; append-only events with `xact`; read at any version; named snapshots; diff between versions; add from spans with origin link; idempotent JSONL sync | Covered; restore is "read old version and re-insert", no restore preview |
| Online scoring | Scorers applied to production logs | `cerebro score-logs` with scorer specs and sampling | Covered (batch, not streaming) |
| Loop (assistant) | Natural-language assistant that runs SQL, diagnoses traces, writes scorers, builds datasets, runs and compares experiments, opens PRs; asks before saving | No built-in chat model. The **MCP server** exposes the store (SQL, compare, patterns, traces, datasets, reports) to whatever agent you use, and the **skills** give that agent the procedures | Covered by a different design: bring your own agent |
| Patterns / Topics | Scheduled discovery of recurring problems with severity, first/last seen, affected users, evidence traces, suggested fix, "copy as prompt" | `cerebro patterns`: groups failures by signature, finds over-represented metadata and keywords, severity, first/last seen, affected traces/users, evidence, suggested next step, Markdown brief | Covered heuristically (counts, not an LLM); not scheduled by itself; no Topics faceting |
| CI | GitHub Action posts PR comment with improvements/regressions; `bt eval --json` | `cerebro gate --strict` exit code; `--markdown` writes the result (failed checks and critical cases first, scores against the baseline, what it does not show) and the sample workflow keeps one PR comment updated per push and adds it to the job summary | Covered, as a workflow you copy rather than a hosted app |
| Use-case intake | Not a named feature in pages read | `cerebro intake new` / `score`: fifteen yes/no/unknown questions with evidence, a deterministic route (build, delay, redirect, backlog), undecided when unknowns could change it, Markdown with the ARD outline | Cerebrotrust-specific, from the FDE method's step 1 |
| Reports | Experiment UI views | Markdown + HTML report with verdict, intervals, expectations, patterns, notable rows, method, and generated **"what this report does not show"** | Beyond the reference in this one respect |
| Expectations | Not a named feature in pages read | `cerebrotrust.toml` [expectations]: thresholds, must-nevers, latency/cost budgets, regression limits, a critical-case veto, pass^k minimums, unmeasured-is-not-passed | Cerebrotrust-specific |
| Critical cases | Not a named feature in pages read | Rows tagged `critical` are tracked per case: failures in the summary, newly failing and fixed in `compare`, first in the report's verdict, `[expectations.critical] max_errors` in the gate | Cerebrotrust-specific, from the FDE method's critical-error list |
| Trials | Trials per row (`trialCount`) | `trials=` per row; summary adds pass@k and pass^k per score, counts cases separately from trial runs | Covered; pass^k is Cerebrotrust-specific |
| Human baseline | Not a named feature in pages read (human review scores outputs, it does not import the current process's answers) | `import_outputs` / `cerebro import-outputs`: recorded answers become an experiment with recorded handle time and cost; uncovered cases left out and counted; recorded runs never become an automatic baseline | Cerebrotrust-specific, from the FDE method's baseline and shadow steps |
| Held-out split | Not a named feature in pages read | Deterministic dev/holdout split by record-id hash (pinnable per row), `Dataset.view(split=, version=)` recorded on the experiment, report gap when only dev was scored | Cerebrotrust-specific |
| Playgrounds, prompt versioning | Documented (pages not read) | Not built | Missing |
| Dashboards, alerts, automations | Documented via Loop (pages not read) | Not built; SQL + scheduled CLI runs are the substitute | Missing |
| SDK languages | Python, TypeScript, Go, Ruby, C#, Java examples | Python (full), JS/Node (tracing + Anthropic wrapper), any language via proxy or HTTP ingest | Partial |
| Hosting / data plane | Hosted SaaS, self-hosting / BYOC (pages not read) | Runs wherever you run it: laptop, customer VM, CI. Single process, single file | Different model |
| Compliance (SOC 2 Type II, GDPR, HIPAA) | Claimed for the hosted product | **None.** Compliance belongs to an operated service and its organization, not to a repository. Cerebrotrust gives you controls that help (local storage, `capture=sizes`, redaction hook, no auth headers stored, read-only SQL for agents) but is not certified for anything | Not applicable; do not claim |

## Design differences on purpose

- **Local-first, zero dependencies.** An FDE can drop it into a customer
  environment that allows no new services and no outbound data. Standard
  library Python; SQLite; the viewer is one HTML file.
- **Proxy first.** Most customer apps can have their model base URL changed
  in config long before anyone approves a code change.
- **Bring your own agent.** The assistant layer is an MCP server plus skills,
  so the reasoning model is the one the customer already approved.
- **Honest reporting.** Unmeasured checks are not passed, unknown costs are
  unknown, and every report lists its own gaps.
- **Propose, then adopt.** Borrowed from ARTEX's self-improvement contract:
  patterns and agents propose changes; experiments on held data decide; a
  person adopts.

## Known limits

- Scale: SQLite is fine for hundreds of thousands of spans on one machine,
  not for a fleet's production traffic. The store interface is small
  (`store.py`) so a Postgres or ClickHouse backend can replace it.
- Pattern discovery is count-based and needs scored rows. It finds groups;
  it does not explain them. Use an agent (MCP) for explanations.
- Streams through `wrap_*` and auto-patch record timing only; the proxy
  records full streams.
- The viewer has no authentication; bind it to localhost (the default) or
  put it behind your own.
