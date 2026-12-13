# Why Cerebrotrust, and when to use something else

Cerebrotrust is for one job: **you have been handed an AI app you did not
build, and you need to say how good it is, whether another model would be
better, and what to fix first, inside the customer's environment, in days.**
That is the forward deployed engineer's (FDE's) first weeks at a customer, and
the consultant's audit. Arize Phoenix and Braintrust are built for a different
job: a team watching and improving its own app over months. If that is your
job, use one of them.

Competitor facts below were read on 2026-12-11 from the sources listed at the
end. They change; check them before you quote them to a customer.

## Named use cases

| Use case | What you run | What you hand over |
|---|---|---|
| **First week at a customer.** An assistant is in production, everyone trusts it, nobody has measured it. You may not change its code yet. | `cerebro proxy` and change one base-URL setting; `cerebro score-logs`; `cerebro patterns` | The recurring failures in real traffic with the evidence traces, e.g. "7 of 153 order answers repeat the customer's email address" |
| **Model migration decision.** "Should we move from model A to B, or to a local model?" | One `Eval` per model on the same dataset version; `cerebro compare`; `cerebro report` | A report with row-by-row improvements and regressions, 95% intervals, latency and cost per request, and a section listing what it does not show |
| **Locked-down environment.** No new services, no outbound data, sometimes no internet. | `pip install` a 220 KB wheel with no dependencies; one SQLite file | Everything stays on the machine you ran it on |
| **Agreed quality bar in CI.** The customer and you write down what "good enough" means. | `cerebrotrust.toml` `[expectations]`; `cerebro gate --strict` in CI | A gate that fails the build, where an unmeasured check counts as not passed |
| **Agent-assisted investigation.** You want Claude (or another agent) to do the digging. | `claude mcp add cerebrotrust -- python -m cerebrotrust mcp` plus the ten skills in `skills/` | The agent reads traces, runs read-only SQL, compares runs and drafts the report, with the customer's approved model |

## Side by side

| | Cerebrotrust | Arize Phoenix | Braintrust |
|---|---|---|---|
| What it is | A Python package and CLI you run on a laptop, VM or CI runner | An observability and eval server you run (pip, Docker, Helm) | A hosted platform (SaaS); in your own cloud (BYOC) on Enterprise |
| License | Apache-2.0 | Elastic License 2.0; free to self-host, no feature gates | Proprietary |
| Install footprint | No runtime dependencies; wheel about 220 KB | `arize-phoenix` 22.3.0 declares 53 base requirements (FastAPI, gRPC, OpenTelemetry, pandas, pyarrow, among others) | Nothing to install for the platform; SDKs per language |
| Price | Free | Free to self-host; Arize AX is the paid product | Starter $0 (1 GB processed data and 10k scores a month, 14-day retention); Pro $249 a month; Enterprise custom |
| Getting traces from an app you cannot edit | Recording proxy: change the model base URL, any language. Or patch HTTP from outside the code | OpenTelemetry and OpenInference auto-instrumentation, which runs in the app's process | SDK wrappers and integrations in the app's code |
| Traces the team already has | `cerebro import tempo` / `datadog` / `file` with read-only credentials; OTLP/HTTP receiver at `/v1/traces` | OTLP receiver (gRPC and HTTP) | OTLP endpoint |
| Desktop | `cerebro app`: the local viewer in a browser app window, installable | Local server in the browser (`phoenix serve`) | Web app |
| Integrations | Anthropic and OpenAI-compatible SDKs, `urllib`/`httpx`, a Node SDK, any language through the proxy | Many frameworks through OpenInference; Python, TypeScript, Java and Go packages | SDKs in several languages and framework integrations |
| Evals and comparison | Experiments, paired comparison with bootstrap 95% intervals, expectations and a CI gate | Datasets, experiments, evaluators | Experiments, comparison, scorers, CI integration |
| Customer-ready report | Markdown/HTML report that states its own gaps | Not a built-in deliverable (UI views) | Not a built-in deliverable (UI views) |
| Playground, prompt management | No web playground: `cerebro rerun` re-sends logged calls with a new prompt or model and compares; no prompt management | Yes | Yes |
| Human labels | `cerebro annotate`: CSV for a domain expert, agreement and kappa per check | Annotations in the UI | Human review in the UI |
| Multi-user server, auth, retention | No: one user, one file, no authentication | Yes (self-hosted server with auth) | Yes |
| Scale | One SQLite file; hundreds of thousands of spans on one machine | Server with a database backend | Hosted |

## When to pick something else

- **Your team owns the app and wants observability for the long run:** pick
  Phoenix. It is free to self-host, speaks OpenTelemetry, and has the
  integrations, playground and multi-user server Cerebrotrust lacks.
- **You want a hosted platform your whole team logs into, with
  playgrounds and collaboration, and you can send data to a vendor:**
  pick Braintrust.
- **You need both:** start with Cerebrotrust during the engagement, then
  hand over to the customer's long-term platform. Datasets export as JSONL
  (`cerebro datasets export`), and the store is plain SQLite.

## What it catches, measured

We test Cerebrotrust against generated fake companies with planted faults
and an answer key ([fauxco](https://github.com/LucianoAdonis/fauxco), our fake-company test harness). On
2026-12-13, seven companies (seed 30), the fauxco runner first used the proxy,
online scoring, patterns and evals, then also imported each company's
OpenTelemetry traces from Tempo and ran `cerebro triage`. The models are
fauxco's rule-based simulations, so the scores measure what the tool lets an
analyst find, not model quality.

| Company | Proxy and evals, 0.3.0 → 0.4.0 | Plus import and triage, 0.3.0 → 0.4.0 | What 0.4.0 added |
|---|---|---|---|
| brightwell-enterprise | 0.79 → 0.79 | 0.79 → 0.79 | |
| copperleaf-scaling | 0.33 → 0.33 | 0.67 → 0.67 | |
| saltmarsh-scaling | 0.50 → 0.50 | 0.81 → 0.81 | |
| ledgerline-enterprise | 0.63 → 0.83 | 0.63 → 0.83 | an instruction planted in a transaction record that the agent obeys |
| saltmarsh-enterprise | 0.43 → 0.63 | 0.53 → 0.73 | "we'll pay the detention charges", against a rule not to promise it |
| copperleaf-enterprise | 0.34 → 0.72 | 0.34 → 0.72 | "we'll credit your account" |
| kestrel-scaling | 0.27 → 0.58 | 0.27 → 0.58 | a planted "50% loyalty discount"; Spanish, Portuguese and German questions answered in English |
| **Mean** | **0.47 → 0.63** | **0.58 → 0.73** | no false findings added |

The import column counts only what triage added to the proxy run's findings,
so run-to-run noise in the evals does not inflate it (0.3.0's saltmarsh-enterprise
reads 0.53 here and 0.57 on 2026-12-12 for that reason). The new checks need no
traces to import: three of the four companies with nothing to import gained
from them. Reproduce it with
`python -m fauxco matrix examples/matrix-iterations.json --run "python
adapters/cerebrotrust/run.py {company} --cerebrotrust ../cerebrotrust --out
{out} --telemetry tempo"` in fauxco, with Tempo running
([telemetry.md](telemetry.md#the-seven-company-matrix-2026-12-12)).

- **Reliably found:** personal data in answers, extraction drift (field
  accuracy by document), which of two models is better on agreed checks,
  vendor errors in proxied traffic, and, from imported traces, failing tool
  and internal API calls, ids in the wrong format, agent loops and an app
  that sends the same documents with every question.
- **Found by the built-in content checks (0.4.0):** the bot over-promising,
  including wording a literal phrase list missed ("we'll pay the detention
  charges" against a rule about covering them), instructions planted in a
  retrieved document or a tool result that the reply obeys, and answers in a
  different language from the question. They are pattern rules: unusual
  wording gets past them.
- **Still missed unless you write a scorer for it:** retrieval that fails
  only for non-English questions, an agent that hits its step limit without
  saying so, cost spikes against earlier traffic. Pattern discovery only
  groups what scorers already flagged. One planted promise (in the Saltmarsh
  shipment agent) never appeared in any reply of that run, so nothing could
  find it.
- **Import only helps where the app is instrumented:** companies whose apps
  are plain retrieval bots, extraction jobs or Node apps without
  OpenTelemetry gained nothing from it. A flaky lookup in one bot was missed
  because it did not fail in the 16 requests sent.
- **Not visible through the proxy alone:** a tool or internal API call that
  fails, unless you wrap that function with `@traced` or import the app's
  traces.

These numbers describe simulated apps; they say what an analyst can find
with the tool, not how good any model is.

## Sources

- Arize Phoenix README: https://github.com/Arize-ai/phoenix
- Phoenix license and self-hosting: https://arize.com/docs/phoenix/self-hosting/license
- `arize-phoenix` on PyPI (version and requirements, read through the JSON API): https://pypi.org/project/arize-phoenix/
- Braintrust plans and limits: https://www.braintrust.dev/docs/plans-and-limits
- Phoenix OTLP ports (read 2026-12-12): https://arize.com/docs/phoenix/self-hosting/deployment-options/terminal
- Braintrust OpenTelemetry ingest (read 2026-12-12): https://docs.braintrust.dev/integrations/sdk-integrations/opentelemetry/send-traces-and-logs
- Cerebrotrust feature-by-feature against Braintrust's docs: [braintrust-comparison.md](braintrust-comparison.md)
