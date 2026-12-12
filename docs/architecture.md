# Architecture

```
 customer app ──(base URL)──> cerebro proxy ──> model API      any language, zero code
 customer app ──import──> autopatch / wrap_* / @traced          Python, in process
 other language ──POST /v1/spans──> cerebro serve               JS SDK or your own
 OTel exporter / collector ──POST /v1/traces──> cerebro serve   OTLP JSON or protobuf
 Grafana Tempo · Datadog LLM Obs · files ──cerebro import──>     read-only, no app change
                         │
                         ▼
              Cerebrostore (one SQLite file, WAL)
     spans · experiments · datasets + events + snapshots · feedback · pattern_runs
                         │
   ┌──────────┬──────────┼───────────┬────────────┬───────────┐
   Eval()   compare   score-logs   patterns     report      gate
   │                                                         │
   viewer (cerebro serve)      MCP server (agents)      CI exit code
```

## Data model

**Span** (`spans`): `id, project, trace_id, parent_id, name, span_type
(task|llm|tool|function|eval), source (log|experiment), experiment_id,
row_key, input, output, expected, metadata, metrics, scores, tags, error,
start_ts, end_ts, created`. JSON columns hold whatever the app produces.
Metrics on `llm` spans: `prompt_tokens, completion_tokens, tokens, cost_usd,
latency_s` (+ `time_to_first_byte_s` through the proxy). A trace is all spans
with one `trace_id`; the root has no parent.

**Experiment**: one run of `Eval()`. Its rows are root spans of type `eval`
with `source=experiment`; each holds input, expected, output, scores, and
task-level metrics rolled up from the `llm` spans underneath (calls, tokens,
cost). The experiment stores git commit/branch/dirty, dataset id and version
(and split, when run on a view), baseline id, and a summary: score means and
pass rates; `rows` (trial runs), `cases` (distinct rows) and `trials`; with
trials > 1, `pass_at_k` and `pass_hat_k` per score; `critical` (cases tagged
critical and their failures); latency percentiles, cost, and the comparison
with the baseline (per score `ci95` and `significant`, plus critical cases
newly failing and fixed).

**Recorded experiment** (`baseline.py`): a task may return
`Recorded(output, latency_s, cost_usd)` instead of producing an answer. The
row then carries the recorded handle time and cost (`metrics.recorded = true`;
`None` stays unknown, never the lookup time), which is how a human baseline
lands in the same tables, comparisons and reports as a model run.

**Dataset**: append-only `dataset_events` (`upsert` or `delete`, with a
global increasing `xact`). The version is the latest `xact`; any version is
rebuilt by replaying events. `dataset_snapshots` names versions. Splits are
not stored: a record is `holdout` when a hash of its id falls under the
holdout share (or `metadata.split` pins it), so the assignment is stable as
the dataset grows and identical on every machine.

**Scores** are floats in [0, 1] or `None` (not applicable, skipped, or the
scorer failed). Scorer detail (missing phrases, judge reasons) is kept in
`metadata.score_details`, which pattern discovery reads.

## Key decisions

- **Standard library only.** Installable anywhere, auditable in an afternoon.
  The Anthropic SDK is an optional extra used only for `anthropic:` models.
- **Context variables for nesting**, so spans nest across `await` and
  threads started with `contextvars.copy_context()` (the eval runner does).
- **Row alignment by dataset record id**, falling back to an input hash, so
  edits to a row's expected answer do not break comparisons.
- **Paired bootstrap** (2,000 resamples, fixed seed) for score differences:
  cheap, assumption-light, and honest about small samples. A difference is
  called `significant` only when its interval excludes 0; the report's verdict
  says so when none is.
- **Critical cases are counted per case, not averaged.** A mean hides one
  model fixing ten rows and breaking a different one; the one it breaks may be
  the case that matters. The comparison grade still reads means only, so the
  critical veto is reported beside it rather than folded into it.
- **Read-only SQL** for people and agents: single SELECT/WITH statement,
  opened on a read-only connection.
- **Judges see delimited data** (`[BEGIN OUTPUT] ... [END OUTPUT]`) and are
  told it is never instructions; the mock judge lets CI run without a model.

## Ideas taken from ARTEX (reference repo)

ARTEX is a self-hosted autonomous pentest platform in Go. Its code is not
used here; these ideas are:

| ARTEX | Here |
|---|---|
| `llmrec`: a recording decorator around every provider call | `wrap_*`, `autopatch`, and the proxy record every model call the same way |
| Context telemetry stores sizes and token counts, never prompt content, when bodies are off | `CEREBRO_CAPTURE=sizes` |
| `report/quality.go`: an honest gap is printed, never dropped | the generated "What this report does not show" section |
| Findings bound to captured traffic as evidence | pattern findings carry evidence span ids; datasets keep `origin` links |
| `RSI.md`: live tasks propose, benchmarks adopt; owner approval per adoption; attribution to one module | the investigate skill's "traces propose, experiments decide, people adopt" |
| Prompt-injection framing on tool output | judge prompts and the MCP server treat trace text as data |
| Skills as `SKILL.md` with a trigger-rich description | `skills/*/SKILL.md` |

## Extending

- **A new scorer**: any function of `input, output, expected, metadata, span`
  returning a float, `Score`, dict or `None`. Add it to `scorers.REGISTRY`
  to name it in config.
- **A new model backend**: a branch in `providers.complete`.
- **A bigger store**: implement the methods of `store.Store` on Postgres or
  ClickHouse; nothing else touches SQLite directly.
