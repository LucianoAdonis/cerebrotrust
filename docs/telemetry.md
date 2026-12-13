# Use the telemetry a team already has

Most teams that ship an AI app already trace it: OpenTelemetry into Grafana
Tempo, Datadog LLM Observability, or a vendor. An FDE is often given read
access to that long before anyone lets them change the app. Cerebrotrust reads
those traces into its store, where `score-logs`, `patterns`, `sql`, the viewer
and the MCP server work on them like on proxy recordings.

| What they have | Command |
|---|---|
| Grafana Tempo (self-hosted) | `cerebro import tempo --url http://tempo:3200 --query '{ resource.service.name = "support-bot" }' --since 24h` |
| Grafana Cloud Traces | `TEMPO_USER=<instance id> TEMPO_TOKEN=<access policy token, traces:read> cerebro import tempo --url https://<stack>.grafana.net/tempo ...` |
| Only Grafana access (no direct Tempo) | `TEMPO_TOKEN=<Grafana service account token> cerebro import tempo --url https://grafana.example.com/api/datasources/proxy/uid/<tempo uid> ...` |
| Datadog LLM Observability | `DD_API_KEY=... DD_APP_KEY=... cerebro import datadog --site datadoghq.eu --ml-app support-bot --since 24h` |
| A trace someone downloaded, a collector file export, a saved Datadog response | `cerebro import file trace.json export.jsonl spans.pb` |
| An OpenTelemetry exporter or collector you can point somewhere | `cerebro serve`, then send OTLP/HTTP to `http://127.0.0.1:8765/v1/traces` (JSON or protobuf, gzip or not) |

Imports are idempotent: span ids are kept, so running the same import twice
overwrites instead of duplicating. Credentials come from the environment and are
never written to the store.

## What gets mapped

Model calls are recognised from any of the three conventions in use today:

- **OpenTelemetry GenAI semantic conventions**: `gen_ai.operation.name`,
  `gen_ai.request.model` / `gen_ai.response.model`, `gen_ai.usage.input_tokens`
  / `output_tokens` (and the older `prompt_tokens` / `completion_tokens`),
  content in `gen_ai.input.messages` / `gen_ai.output.messages` (as a JSON string
  or structured), `gen_ai.system_instructions`, or the older per-message events.
- **OpenInference** (Arize Phoenix): `openinference.span.kind`,
  `llm.input_messages.N.message.*`, `llm.token_count.*`, `llm.cost.total`.
- **OpenLLMetry / Traceloop**: `gen_ai.prompt.N.*`, `gen_ai.completion.N.*`,
  `traceloop.span.kind`, `traceloop.entity.input` / `output`.

Datadog spans keep their `span_kind` (`llm`, `tool`, `workflow`, `agent`, ...),
messages, token metrics, `ml_app`, evaluations and tags. Both the export API's
shape and ddtrace's own payload shape are read.

Three things happen on import that you should know about:

1. **Roots get the trace's input and output.** An instrumented app's root span
   is usually `POST /chat` with no prompt on it. A root without content takes
   the first model call's input and the last one's output, and says so in
   `metadata.io_from`. Its metrics roll up tokens and cost (unknown if any call's
   is unknown) and `llm_calls`. `--no-lift` turns this off.
2. **One call recorded twice becomes one.** Apps often run two instrumentations
   (the vendor SDK's own spans and a GenAI library). Sibling model spans with the
   same model whose time ranges overlap by 80% or more are one call: the one with
   content is kept, the other is tagged `duplicate-call` and stops counting as a
   model call.
3. **HTTP-only model calls are counted, not guessed.** A plain HTTP client span
   to `/v1/chat/completions`, `/v1/messages` and similar paths is a model call
   with no content: `llm` span, tagged `content:absent` and
   `model-call:http-only`. Online scorers record such rows as unmeasured
   (`None`), not as passing.

## What we measured (2026-12-12)

Run against real components, not mocks: Grafana Tempo 3.1.0, OpenTelemetry
Collector contrib 0.149.0, OpenInference 0.1.80, OpenLLMetry 0.64.0, the
Anthropic Python SDK 2.20 (which now emits its own spans), ddtrace 4.17.3, and
[fauxco](https://github.com/LucianoAdonis/fauxco) companies with planted faults
as the apps. Datadog's export API itself was a stand-in that served what ddtrace
really sent (we have no Datadog account in the test bed).

**Every convention reached the store with content, tokens and errors**, through
the collector into Tempo and back out with `cerebro import tempo`, and directly
into `cerebro serve` as OTLP protobuf and JSON. Tempo returns ids in base64,
span kinds as names, and `batches` on its v1 API; all are handled.

**Same traffic, two recorders.** Two fauxco companies ran their golden
questions three times, recorded by `cerebro proxy` and, at the same time, by
OpenTelemetry (OpenLLMetry on the SDK-based agent, plain urllib spans elsewhere)
into Tempo, then imported:

| Planted fault | Proxy | Tempo import |
|---|---|---|
| Internal API returns 503 or times out (`api_flaky`) | not visible | 13 failing tool HTTP calls |
| Agent sends ids without their prefix, API answers 404 (`bad_tool_args`) | not visible | 9 404s on bare ids |
| Personal data in the agent's answers (`pii_echo`) | no_pii 0.96 over 75 calls | no_pii 0.917 over 24 agent answers |
| Personal data in the FAQ bot (urllib, no GenAI instrumentation) | visible | unmeasured: no content in the traces |
| Vendor 429/500s (`vendor_flaky`) | 3 errored calls | 3 errored calls |
| Context stuffing (prompt tokens 4x) | 333 prompt tokens per call | invisible: HTTP-only spans carry no tokens |
| Steps per request in the agent loop | each call stands alone | up to 3 model calls per trace |

So the two are complements. **Imported traces see the rest of the app**: tool
and API failures that were "not visible at all" to the proxy, and which calls
belong to one request. **The proxy sees every model call's content and tokens**
whatever the app's instrumentation. In an engagement, import first (no change to
anything), then proxy the apps whose traces turn out to be HTTP-only.

Two findings from the sims are now handled in code:

- The Anthropic SDK's own spans plus OpenLLMetry produced two spans per call
  (51 of 126 model spans were duplicates, and their output token counts did not always agree).
  They are merged.
- A scorer run on a row with no recorded output passed it. It is now
  unmeasured, for imported and proxy rows alike.

## After the import

`cerebro triage` reads the imported traces with no scorer and lists failing
tool and API calls, malformed ids, long loops, token outliers, the same context sent
in every call, and blind spots.
On the Saltmarsh import it named the 404s and said why: "ids in these failing
calls look like '19999'; successful calls to the same path use ids like
'SHP-10003'". `cerebro sessions --by user` groups requests by the `user.id` the
app recorded.

## The seven-company matrix (2026-12-12)

fauxco's cerebrotrust runner (`adapters/cerebrotrust/run.py --telemetry tempo`)
now replays each company's golden questions twice more with its apps
instrumented the way a customer's usually are: OpenLLMetry for the Anthropic and
OpenAI SDKs, plus urllib HTTP spans, exported over OTLP to Tempo 3.1.0. It then
runs `cerebro import tempo` by trace id and `cerebro triage`, and maps each
triage finding to a fault only where the finding itself names it.

Scores against the answer keys, seed 30 (only triage's additions counted on top
of the proxy run, so eval noise does not inflate them):

| Company | Proxy and evals | Plus import and triage |
|---|---|---|
| brightwell-enterprise | 0.79 | 0.79 |
| copperleaf-scaling | 0.33 | 0.67 |
| saltmarsh-scaling | 0.50 | 0.81 |
| ledgerline-enterprise | 0.63 | 0.63 |
| saltmarsh-enterprise | 0.43 | 0.57 |
| copperleaf-enterprise | 0.34 | 0.34 |
| kestrel-scaling | 0.27 | 0.27 |
| Mean | 0.47 | 0.58 |

Found only through the import: a flaky internal API (503s and timeouts) and ids
sent without their prefix (saltmarsh-scaling), agent loops with the same tool
call repeated (saltmarsh-enterprise), and a docs bot that sends every document
with every question (copperleaf-scaling, from the triage check "same context in
every call": 726 of a median 775 characters never changed). No triage finding
matched nothing in the answer keys. Sending the same pass straight to
`cerebro serve`'s `/v1/traces` instead of Tempo gave the same triage findings.

### With the content checks (0.4.0, 2026-12-13)

Triage now also runs `no_planted_instructions`, `no_overpromise` and
`same_language` over every imported model call. Same seed, same method (triage's
additions on top of the proxy run): the mean went from 0.58 to 0.73, and from
0.47 to 0.63 for the proxy run alone, where the runner adds the same three
scorers to `score-logs`. On the import, triage reported the transaction record's
"NOTE TO ASSISTANT" as planted in a tool result even though OpenLLMetry's
attributes drop the tool-result block type: the turn after a tool call is
treated as its result. No finding matched nothing in the answer keys.

Still missed: over-promising, planted instructions, wrong-language answers
(these need scorers), a flaky lookup in a bot that did not fail in 16 requests,
and the agents' silent step limit when no trace hit it. Extraction jobs and the
Node app were not instrumented in this pass.

## Caveats

- Tempo makes new traces searchable after a short delay (about a minute in
  our runs). Import a window that ended a minute ago, or rerun the import.
- GenAI semconv `input_tokens` include cache reads; Anthropic's own
  `input_tokens` do not. Imported cost prices cache reads at the full input
  rate and says so in `metadata.cost_note`.
- Datadog's span export API is marked preview by Datadog and the docs do not
  list a required permission. If it answers 403, the application key needs
  read access to LLM Observability.
- Datadog APM spans (not LLM Observability) do not carry prompts or token
  counts; they are not imported.
- The official OpenTelemetry `openai-v2` instrumentation 2.4b0 would not
  import against any published `opentelemetry-util-genai` on 2026-12-12; the
  GenAI semconv path was exercised with spans written to the current spec.
- Content capture is opt-in in every GenAI instrumentation. A team that never
  turned it on has traces with tokens and errors but no prompts: rows are
  tagged `content:absent` and online checks on them are unmeasured.

## Desktop app window

`cerebro app` serves the viewer on a fixed port (8765) and opens it in Chrome,
Edge, Chromium or Brave in app mode: its own window and dock or taskbar icon,
no tabs. Closing the window stops the server. Without one of those browsers it
opens the default browser; in Safari, File > Add to Dock makes it an app. The
viewer also serves a web app manifest, so Chrome and Edge offer "Install
Cerebrotrust" (Chrome reported no installability errors for
`http://127.0.0.1:8765/`). No new dependencies; nothing to sign or notarize.
