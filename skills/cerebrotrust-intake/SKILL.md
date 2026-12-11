---
name: cerebrotrust-intake
description: "Use when someone proposes building an AI agent for a workflow, when several candidate use cases compete for one team, or before any build starts: scores each candidate on the same fifteen technical, commercial and readiness questions, routes it to build, delay, redirect or backlog, starts the Agent Requirement Document, and records the current process's baseline numbers in the units the agent will later be scored in."
---

# Intake: route the use case, then baseline the current process

Covers steps 1 and 2 of the FDE method (Prioritize, Discover). The output is
two files the owner signs off on: `intake.md` (the scored questions, the route,
and the ARD outline) and `baseline.jsonl` (how the work is done today, in numbers).

## 1. Score the candidate (step 1)

Start a form per candidate and fill it in with the people who own the work,
not with the requester alone:

```
cerebro intake new "Invoice matching"     # writes invoice-matching.intake.toml
```

Record yes, no or unknown, and one line of evidence for each answer (readiness
questions also take `dated` with a date). An unknown is not a yes, and an
answer nobody can point to is closer to unknown than to yes.

**Technical fit: is the work agent-shaped?**

1. Orchestration: does it span several steps and systems, with reasoning between them?
2. Judgment: does each case need interpretation of context, ambiguity or policy, rather than fixed rules?
3. Steerability: is there a written SOP, policy or template, or could someone write one in days?
4. Verifiable output: is the output structured and checkable (a report, filing, extraction, decision memo)?
5. Definability: can you name the trigger, the inputs and what done looks like, in one sentence each?

**Commercial fit: should it be built?**

6. Business value: is there a measurable outcome the business cares about (cost, cycle time, capacity)?
7. Volume and frequency: high enough that automation clears an ROI bar once cost per case is included?
8. Error tolerance: can the workflow tolerate the agent's error mode and risk profile?
9. Compensating controls: are controls layered (maker-checker, reconciliations, attestations)?
10. Durability: will it still be worth having in a year?

**Readiness: in place, or with a firm date**

11. Systems: source systems and APIs named, credentials and network paths confirmed.
12. Process knowledge: current SOPs and documented decision logic.
13. Data access: read access to live production data, ideally with a way to snapshot it.
14. People: a business DRI with the authority to settle disputed cases.
15. Security and compliance: review path identified and started in parallel with the build.

## 2. Route it

```
cerebro intake score                      # every *.intake.toml here; writes <name>.intake.md
```

The command applies the rules below the same way to every candidate. When
unknowns could change the route it says **undecided** and names the questions
that decide it: get those answered before anyone argues about the route.

The method defines build and delay. The redirect and backlog conditions below
are our reading, so say that when you present them.

- **Build:** technical and commercial fit pass, readiness in place or dated.
- **Delay:** agent-shaped, not ready. Leave a short list of what has to change, each with an owner.
- **Redirect** (our reading): not agent-shaped. An existing Claude product, a non-AI tool or plain code does it better.
- **Backlog** (our reading): agent-shaped, but the business case does not clear the bar yet. Note what change in volume or value reopens it.

Treating a single "no" as decisive is also our reading; if the owner wants to
weigh answers differently, write the reason in the form's evidence and decide
by hand. Fill `decided_by` in the form: `intake.md` carries the route, the date
and that name, and the generated ARD outline when the route is build. This is
the first of the method's three written gates.

## 3. Start the ARD (from day one)

The Agent Requirement Document has seven sections. Create them now, even
mostly empty, and fill them as discovery goes:
business problem and impact; current-state workflow; proposed agent scope;
guardrails and human review; evaluation and success criteria; security and
governance; roles, risks and timeline.

## 4. Baseline the current process (step 2)

Observe the workflow end to end with the SMEs, then record, per case, what the
current process did. Use the units the agent will later be scored in, or the
two can never be compared.

- Volume and frequency (cases per day or week).
- Cycle time per case (start to done, and hands-on time if different).
- Error rate, and which errors are critical.
- Quality on the rubric the acceptance criteria will use.
- Cost per case where it is known. Leave it empty when it is not; do not estimate silently.

Save sampled cases as two files. The cases, as the agent will see them, go in
a dataset (`baseline-cases.jsonl`, one per line); tag the ones whose mistakes
are critical:

```json
{"id": "ticket-1234", "input": {...the case...}, "expected": {...what must be true...},
 "tags": ["critical"], "metadata": {"source": "ticket 1234"}}
```

What the current process did with each case goes in `baseline-answers.jsonl`:

```json
{"id": "ticket-1234", "output": "...what the person answered...", "latency_s": 540, "cost_usd": 6.30}
```

Leave `latency_s` or `cost_usd` out when it was not recorded; it is then
reported as unknown, not as zero. Load both, so the human baseline is an
experiment scored exactly like the agent will be:

```
cerebro datasets add-jsonl baseline --file baseline-cases.jsonl
cerebro datasets snapshot baseline --snapshot discovery
cerebro import-outputs baseline-answers.jsonl --dataset baseline --version discovery \
    --name current-process --source "AP team" --scorers must_include no_pii
```

The same records serve the shadow comparison in step 10 (`cerebrotrust-shadow`)
and the business case at sign-off. Production snapshots carry production data:
agree how they are stored before you copy any.

## Next

Route is build: go to `cerebrotrust-expectations` with the baseline in hand.
The baseline is what keeps the thresholds honest.
