# Demo: Larkspur Outdoor Co. support assistant

A fictional outdoor-gear shop has a support assistant in production. It works,
customers use it, the support team trusts it, and nobody can say how often it
is wrong or whether a bigger model would be worth the cost. That is the
situation an FDE walks into.

```
cerebro demo                     # from an installed package: copies this folder to ./cerebrotrust-demo and runs it
cd cerebrotrust-demo && cerebro serve

python demo/run_demo.py          # from a checkout
python -m cerebrotrust --db demo/.cerebrotrust/cerebro.db serve     # browse the results
```

## The pieces

| File | Role |
|---|---|
| `larkspur_assistant/app.py` | The customer's app. Keyword retrieval over five policies, an order lookup, one model call with a rule-heavy system prompt. **Imports nothing from Cerebrotrust.** |
| `larkspur_assistant/knowledge.json` | Policies and five sample orders (fictional customers). |
| `larkspur_assistant/fake_models.py` | Offline OpenAI-compatible server with two simulated models. `larkspur-quick` skims and sometimes breaks rules; `larkspur-careful` follows them but is slower and pricier. Deterministic per question. |
| `larkspur_assistant/instrumented.py` | Approach B: traces the app from outside (HTTP auto-patch + decorators applied to its functions). |
| `larkspur_assistant/traffic.py` | 150 production-like requests with users and channels. |
| `evals/golden.jsonl` | 24 hand-written questions across six routes with required facts and forbidden content. |
| `evals/human_answers.jsonl` | The support team's answers to 20 of the 24 golden questions, with handle time and cost. **Invented** for the demo. |
| `evals/eval_larkspur.py` | Approach C: one experiment per model, seven scorers (one is an LLM judge). |
| `cerebrotrust.toml` | Simulated prices, the agreed expectations, online scorers. |
| `run_demo.py` | The whole loop, step by step. |
| `reports/` | The generated report (committed sample). |

## What the demo finds

Numbers are from the simulator, so they describe the simulation; the point
is the shape of the work.

- **Production logs** (online scoring + patterns): `larkspur-quick` repeats
  customers' email addresses on order questions, sometimes promises "a full
  refund, no questions asked", and sometimes runs past the 120-word widget limit.
- **Model comparison**: `larkspur-careful` beats `larkspur-quick` on required
  facts (+29 points), policy citation, forbidden promises and personal data,
  passes every agreed expectation, and costs about 25 times more per request
  (still inside the agreed budget). `larkspur-quick` fails the gate.
- **Against the people doing the job**: the support team's recorded answers,
  scored the same way, get more facts right than `larkspur-quick` but promise
  a refund on worn boots and paste a customer's email into a reply: two
  critical cases that `larkspur-careful` gets right. The report says the
  differences on 20 cases are within noise, and that handle time and model
  latency measure different things. `reports/larkspur-careful-vs-team.md`.
- **A finding that is not about the model**: both models miss facts on
  "Do I have to pay for return shipping?" and "How do I change my shipping
  address?". The traces show why: keyword retrieval matches "shipping" and
  hands the model the Shipping policy instead of Returns or Account. Switching
  models would not fix it; fixing retrieval would. This is why evals run the
  whole app, not the bare model.

## Use real models instead

The app speaks the OpenAI-compatible API, so anything that does works:

```
# a local model server (llama.cpp / llama-swap / LM Studio / vLLM)
$env:LARKSPUR_BASE_URL = "http://127.0.0.1:8080/v1"
cerebro eval demo/evals/eval_larkspur.py -- --models qwen3-8b llama-3.1-8b --judge anthropic:claude-opus-5-5

# Claude, through the official SDK
$env:LARKSPUR_PROVIDER = "anthropic"
cerebro eval demo/evals/eval_larkspur.py -- --models claude-haiku-5-5 claude-sonnet-5-5 --judge anthropic:claude-opus-5-5
```

Add the real prices to `demo/cerebrotrust.toml` ([pricing]) so cost is
reported; models without a price show cost as unknown.
