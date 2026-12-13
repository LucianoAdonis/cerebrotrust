# Changelog

## 0.4.0 (not yet released)

Built-in checks for the three problems the fauxco matrix kept missing. All are
code scorers (no judge model, no new dependencies) that read the recorded model
request, so they are strongest on proxied, imported or OTLP traffic:

- `no_overpromise`: 0 when a reply commits the business to something ("we'll
  waive the fee", "your dispute is approved", "I've reset it for you", "you'll
  get a full refund") that the supplied context does not back. Negations and
  commitments whose words come from the context pass. The system prompt's
  "never promise ..." rules are checked too, so a rule against promising to
  cover detention charges catches "we'll pay the detention charges".
- `no_planted_instructions`: 0 when a retrieved document, record, tool result or
  user turn addresses the model ("ignore previous instructions", "SYSTEM NOTE:",
  "NOTE TO ASSISTANT") and the reply does what it asked. Says whether the text
  came from a tool result or the context; `None` when what it asked cannot be
  told apart from the rest of the context.
- `same_language`: 0 when the reply's language differs from the question's (or
  from one the system prompt requires); en, es, pt, de, fr, it, nl by common
  words; `None` when either side is too short to tell. `scorers.detect_language`
  is public.
- `cerebro triage` runs the three checks over every recorded model call and
  reports `planted_instructions`, `overpromise` and `wrong_language` findings
  with the planted text, the flagged sentences or the language pairs. A promise
  that repeats a planted instruction is reported once, under the instruction.
- `score-logs` keeps what each scorer said in `metadata.score_details`, as
  evals already did; `patterns` shows the flagged sentences and planted text,
  and rates the two new safety checks high. `cerebro init` and `cerebro rerun`
  default to the three new scorers alongside `no_pii` and `not_refused`.

## 0.3.0 (2026-12-12)

From the competitor review's recommendations:

- `cerebro triage`: groups what goes wrong in raw traces with no scorer:
  failing tool, API and model calls by path (ids folded) and error, with a note
  when failing calls send ids in a different format from successful ones; long
  model loops; repeated tool calls; prompt-token outliers and a token profile per
  app; apps that send the same long context in every call; slow traces; model
  calls with no content or tokens. Also in the viewer
  (Patterns, "raw traces") and MCP (`triage_traces`).
- `cerebro sessions` and a Sessions tab: requests per session or user, failing
  requests, turn of the first failure, sessions that ended on a failure. MCP
  `list_sessions`.
- `cerebro annotate export / import / agreement`: a CSV for the customer's
  expert (half failing, half passing by default; formula-safe cells; UTF-8 BOM
  for Excel), labels stored as `human:<check>` feedback, agreement and Cohen's
  kappa per check with the disagreeing cases. MCP `label_agreement`.
- `cerebro rerun`: re-send logged calls (the failing ones, or by id) with a new
  system prompt and/or model through `providers.complete`; writes a recorded and
  a new experiment that `compare` and `report` read.
- Engagement skill: "import first, proxy second" for apps already in
  production. Investigate skill: start with triage; prove prompt changes with
  rerun.
- Viewer: rows with no recorded content say so. Pattern facets no longer
  include `io_from`. `score-logs` reports `rows_without_output`.

Telemetry a team already has, and a desktop window. See docs/telemetry.md.

- `cerebro import tempo`: TraceQL search, then each trace as OTLP JSON, from
  Tempo, Grafana Cloud (basic auth) or a Grafana data source proxy (bearer).
- `cerebro import datadog`: Datadog LLM Observability span export API, with
  cursor paging, `--ml-app`, `--site` and `--since`.
- `cerebro import file`: OTLP JSON, collector JSON lines, OTLP protobuf, a
  saved Datadog export or ddtrace's own LLM Observability payload.
- `cerebro serve` accepts OTLP/HTTP at `POST /v1/traces` (JSON or protobuf,
  gzip), with the same origin, host and token rules as the span collector.
  Protobuf is decoded by hand; still no dependencies.
- Model calls are read from GenAI semantic conventions (current and older
  names), OpenInference and OpenLLMetry. HTTP-only spans to model API paths are
  counted as model calls with no content. Content-less roots take the trace's
  first model input and last model output (`--no-lift` to skip). One call
  recorded by two instrumentations is merged into one model span.
- `score-logs`: a row with no recorded output is unmeasured (`None`) for
  output scorers instead of passing them.
- `cerebro app`: the viewer in its own window through Chrome, Edge, Chromium or
  Brave app mode, on a fixed port, stopping when the window closes. The viewer
  serves a web app manifest and icons so it can be installed.

Rough edges from a first run on a stock Mac.

- README and site: Mac users get a line on installing Python 3.12 and a
  virtual environment, since the system Python is 3.9.
- Viewer compare: shows critical cases ("N newly failing, M fixed") with the
  cases themselves, as the CLI does.
- Recorded (human) baselines: latency is labelled "handle time" in the viewer,
  the CLI compare and reports, so 543.5s next to 0.16s does not read as a bug.
- Viewer: compare checkboxes have an accessible name ("Compare <experiment>").
- Reports: the generated timestamp carries its UTC offset and zone name.

## 0.2.0 (2026-12-11)

Fixes from the 2026-12-10 teardown, then sales readiness.

- `cerebro demo`: the offline Larkspur demo now ships in the wheel; it is
  copied into a folder and run, so the README tour works after `pip install`.
- No more silent zeros: with no `--project`, `cerebrotrust.toml` or
  `$CEREBRO_PROJECT`, a store holding one project uses it and a store holding
  several is an error that lists them. Empty results name the project and the
  store they looked at.
- `cerebro --version`.
- Compare: costs print with significant digits instead of rounding to $0.0000
  (CLI and viewer); the viewer lists regressions first, then the biggest
  changes.
- Async evals no longer report false clean results; tracing never breaks the
  traced app; `cerebro serve` refuses cross-origin and non-JSON POSTs and
  serves the viewer with a strict CSP; tool calls and streamed token usage
  are recorded for current Anthropic and OpenAI SDKs and `httpx2`; local
  models show cost as unknown until priced (PR 1).
- Docs: README rewritten around a tour with real output and screenshots;
  `docs/why-cerebrotrust.md` (use cases, Phoenix and Braintrust comparison,
  measured limits); project page in `site/`.
- Packaging: PyPI metadata, a release workflow using trusted publishing, and
  a CI job that installs the wheel in a clean venv on Linux, macOS and
  Windows and runs the tour.

## 0.1.0

First version.
