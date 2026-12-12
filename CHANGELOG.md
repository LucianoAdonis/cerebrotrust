# Changelog

## Unreleased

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
