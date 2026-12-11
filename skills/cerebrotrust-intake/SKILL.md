---
name: cerebrotrust-intake
description: "Use when someone proposes building an AI agent for a workflow, when several candidate use cases compete for one team, or before any build starts: scores each candidate on the same fifteen technical, commercial and readiness questions, routes it to build, delay, redirect or backlog, starts the Agent Requirement Document, and records the current process's baseline numbers in the units the agent will later be scored in."
---

# Intake: route the use case, then baseline the current process

Covers steps 1 and 2 of the FDE method (Prioritize, Discover). The output is
two files the owner signs off on: `intake.md` (the scored questions, the route,
and the ARD outline) and `baseline.jsonl` (how the work is done today, in numbers).

## 1. Score the candidate (step 1)

Ask each question of the people who own the work, not of the requester alone.
Record yes, no or unknown, and one line of evidence for each answer. An
unknown is not a yes.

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

The method defines build and delay. The redirect and backlog conditions below
are our reading, so say that when you present them.

- **Build:** technical and commercial fit pass, readiness in place or dated.
- **Delay:** agent-shaped, not ready. Leave a short list of what has to change, each with an owner.
- **Redirect** (our reading): not agent-shaped. An existing Claude product, a non-AI tool or plain code does it better.
- **Backlog** (our reading): agent-shaped, but the business case does not clear the bar yet. Note what change in volume or value reopens it.

Write the route, the date and the name of the person who decided at the top of
`intake.md`. This is the first of the method's three written gates.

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

Save sampled cases as `baseline.jsonl`, one per line:

```json
{"input": {...the case as the agent would see it...},
 "metadata": {"human_output": "...", "human_seconds": 540, "critical_error": false, "source": "ticket 1234"}}
```

Load it into a dataset so it is versioned with everything else:

```
cerebro datasets add-jsonl baseline --file baseline.jsonl
cerebro datasets snapshot baseline --snapshot discovery
```

The same records serve the shadow comparison in step 10 (`cerebrotrust-shadow`)
and the business case at sign-off. Production snapshots carry production data:
agree how they are stored before you copy any.

## Next

Route is build: go to `cerebrotrust-expectations` with the baseline in hand.
The baseline is what keeps the thresholds honest.
