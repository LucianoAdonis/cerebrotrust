# Changelog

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
