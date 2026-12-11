"""Intake: score a candidate use case on fixed questions and route it.

Step 1 of the FDE method asks two things of every candidate before anyone
builds: is the work agent-shaped, and is the organization ready. This module
makes that a form instead of a conversation, so every candidate is judged on
the same fifteen questions (the ``cerebrotrust-intake`` skill explains them):

    cerebro intake new invoice-matching        # writes invoice-matching.intake.toml
    cerebro intake score *.intake.toml         # routes each one, writes <name>.intake.md

Each answer is ``yes``, ``no`` or ``unknown`` (readiness questions also take
``dated`` with a date: in place by then), plus one line of evidence.

Routing, applied in order:

- any technical-fit ``no``   -> redirect  (not agent-shaped)          [our reading]
- any commercial-fit ``no``  -> backlog   (agent-shaped, case not made) [our reading]
- any readiness ``no``       -> delay     (agent-shaped, not ready)
- everything ``yes``/dated   -> build

The method defines build and delay; the redirect and backlog conditions are
our reading and the generated file says so. An ``unknown`` is not a yes: the
route is computed for every way the unknowns could resolve, and if they could
change it the result is ``undecided`` with the questions that decide it.
"""

from __future__ import annotations

import datetime as dt
import itertools
import re
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    tomllib = None  # type: ignore

GROUPS = {
    "technical": "Technical fit: is the work agent-shaped?",
    "commercial": "Commercial fit: should it be built?",
    "readiness": "Readiness: in place, or with a firm date",
}

# (key, group, short label, question)
QUESTIONS: list[tuple[str, str, str, str]] = [
    ("orchestration", "technical", "Orchestration",
     "Does it span several steps and systems, with reasoning between them?"),
    ("judgment", "technical", "Judgment",
     "Does each case need interpretation of context, ambiguity or policy, rather than fixed rules?"),
    ("steerability", "technical", "Steerability",
     "Is there a written SOP, policy or template, or could someone write one in days?"),
    ("verifiable_output", "technical", "Verifiable output",
     "Is the output structured and checkable (a report, filing, extraction, decision memo)?"),
    ("definability", "technical", "Definability",
     "Can you name the trigger, the inputs and what done looks like, in one sentence each?"),
    ("business_value", "commercial", "Business value",
     "Is there a measurable outcome the business cares about (cost, cycle time, capacity)?"),
    ("volume", "commercial", "Volume and frequency",
     "Is volume high enough that automation clears an ROI bar once cost per case is included?"),
    ("error_tolerance", "commercial", "Error tolerance",
     "Can the workflow tolerate the agent's error mode and risk profile?"),
    ("compensating_controls", "commercial", "Compensating controls",
     "Are controls layered (maker-checker, reconciliations, attestations)?"),
    ("durability", "commercial", "Durability",
     "Will it still be worth having in a year?"),
    ("systems", "readiness", "Systems",
     "Are the source systems and APIs named, with credentials and network paths confirmed?"),
    ("process_knowledge", "readiness", "Process knowledge",
     "Are current SOPs and the decision logic documented?"),
    ("data_access", "readiness", "Data access",
     "Is there read access to live production data, ideally with a way to snapshot it?"),
    ("people", "readiness", "People",
     "Is there a business DRI with the authority to settle disputed cases?"),
    ("security", "readiness", "Security and compliance",
     "Is the review path identified and started in parallel with the build?"),
]
KEYS = [q[0] for q in QUESTIONS]
BY_KEY = {q[0]: q for q in QUESTIONS}
ANSWERS = ("yes", "no", "unknown", "dated")
ROUTES = {
    "build": ("Build", "Technical and commercial fit pass and readiness is in place or dated.", False),
    "delay": ("Delay", "Agent-shaped and worth building, but not ready. Each gap below needs an owner.", False),
    "redirect": ("Redirect", "Not agent-shaped. An existing Claude product, a non-AI tool or plain "
                 "code is likely to do it better; start there.", True),
    "backlog": ("Backlog", "Agent-shaped, but the business case does not clear the bar yet. Note "
                "what change in volume or value would reopen it.", True),
}
ARD_SECTIONS = [
    "Business problem and impact", "Current-state workflow", "Proposed agent scope",
    "Guardrails and human review", "Evaluation and success criteria",
    "Security and governance", "Roles, risks and timeline",
]


# ------------------------------------------------------------------- files
def template(name: str) -> str:
    """A blank intake form in TOML, every answer ``unknown``."""
    out = [f"# Intake for one candidate use case. Answer each question with the people who own",
           f"# the work: yes, no or unknown, plus one line of evidence. An unknown is not a yes.",
           f"# Readiness questions also take \"dated\" with a date (in place by then).",
           f"# Then: cerebro intake score {_slug(name)}.intake.toml", "",
           f'name = "{name}"', 'workflow = ""        # the work, in one sentence',
           'requested_by = ""', 'decided_by = ""      # who owns the route decision', ""]
    group = None
    for key, g, label, question in QUESTIONS:
        if g != group:
            out += [f"# --- {GROUPS[g]}", ""]
            group = g
        out += [f"[answers.{key}]", f"# {label}: {question}",
                'answer = "unknown"', 'evidence = ""']
        if g == "readiness":
            out.append('date = ""            # with answer = "dated"')
        out.append("")
    return "\n".join(out)


def load(path: str | Path) -> dict:
    if tomllib is None:
        raise RuntimeError("reading TOML needs Python 3.11+")
    form = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    form.setdefault("name", Path(path).name.split(".")[0])
    return form


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "use-case"


# ----------------------------------------------------------------- scoring
def _answer(form: dict, key: str) -> dict:
    raw = (form.get("answers") or {}).get(key) or {}
    if isinstance(raw, str):
        raw = {"answer": raw}
    a = str(raw.get("answer", "unknown")).strip().lower() or "unknown"
    if a not in ANSWERS:
        raise ValueError(f"{key}: answer must be one of {', '.join(ANSWERS)}, not {a!r}")
    if a == "dated":
        if BY_KEY[key][1] != "readiness":
            raise ValueError(f"{key}: only readiness questions can be answered 'dated'")
        if not str(raw.get("date", "")).strip():
            a = "unknown"  # a date that was never set is not a firm date
    return {"answer": a, "evidence": str(raw.get("evidence", "")).strip(),
            "date": str(raw.get("date", "")).strip()}


def _route(values: dict[str, str]) -> str:
    def group_has(group: str, value: str) -> bool:
        return any(values[k] == value for k, g, *_ in QUESTIONS if g == group)
    if group_has("technical", "no"):
        return "redirect"
    if group_has("commercial", "no"):
        return "backlog"
    if group_has("readiness", "no"):
        return "delay"
    return "build"


def score(form: dict) -> dict:
    """Route one form. Unknowns are tried both ways; if they matter, the route is undecided."""
    answers = {k: _answer(form, k) for k in KEYS}
    known = {k: ("yes" if a["answer"] == "dated" else a["answer"]) for k, a in answers.items()}
    unknown = [k for k, v in known.items() if v == "unknown"]
    outcomes: dict[tuple[str, ...], str] = {}
    for combo in itertools.product(("yes", "no"), repeat=len(unknown)):
        outcomes[combo] = _route({**known, **dict(zip(unknown, combo))})
    routes = sorted(set(outcomes.values()), key=list(ROUTES).index)
    route = routes[0] if len(routes) == 1 else "undecided"
    # an unknown decides the route if flipping it alone can change the result
    deciding = [k for i, k in enumerate(unknown)
                if any(r != outcomes[c[:i] + ("no",) + c[i + 1:]]
                       for c, r in outcomes.items() if c[i] == "yes")] if route == "undecided" else []
    groups = {}
    for g in GROUPS:
        ks = [k for k, gg, *_ in QUESTIONS if gg == g]
        groups[g] = {a: sum(1 for k in ks if answers[k]["answer"] == a) for a in ANSWERS}
        groups[g]["total"] = len(ks)
    return {"name": form.get("name"), "workflow": form.get("workflow", ""),
            "requested_by": form.get("requested_by", ""), "decided_by": form.get("decided_by", ""),
            "route": route, "possible_routes": routes, "deciding_unknowns": deciding,
            "answers": answers, "groups": groups, "noes": [k for k in KEYS if known[k] == "no"],
            "unknowns": unknown, "missing_evidence": [k for k in KEYS if answers[k]["answer"] in
                                                       ("yes", "no", "dated")
                                                       and not answers[k]["evidence"]]}


# ----------------------------------------------------------------- output
def to_markdown(r: dict, today: dt.date | None = None) -> str:
    today = today or dt.date.today()
    if r["route"] == "undecided":
        head = ("**Route: undecided.** The unknowns could make this "
                + " or ".join(ROUTES[x][0] for x in r["possible_routes"])
                + ". Answer these first: "
                + ", ".join(BY_KEY[k][2] for k in r["deciding_unknowns"]) + ".")
    else:
        label, why, ours = ROUTES[r["route"]]
        head = f"**Route: {label}.** {why}" + (" *(This route condition is our reading, not "
                                               "the method's.)*" if ours else "")
    out = [f"# Intake: {r['name']}", ""]
    if r["workflow"]:
        out += [f"> {r['workflow']}", ""]
    out += [head, "",
            f"Scored {today.isoformat()} · requested by {r['requested_by'] or '_not recorded_'} · "
            f"route decided by {r['decided_by'] or '_not recorded: the route needs one named owner_'}",
            "", "| Group | Yes | Dated | No | Unknown |", "|---|---|---|---|---|"]
    for g, c in r["groups"].items():
        out.append(f"| {GROUPS[g].split(':')[0]} | {c['yes']} | {c['dated'] or ''} | {c['no']} | {c['unknown']} |")
    group = None
    for key, g, label, question in QUESTIONS:
        if g != group:
            out += ["", f"## {GROUPS[g]}", "", "| Question | Answer | Evidence |", "|---|---|---|"]
            group = g
        a = r["answers"][key]
        ans = a["answer"] + (f" ({a['date']})" if a["answer"] == "dated" else "")
        ev = a["evidence"] or ("_none given_" if a["answer"] != "unknown" else "")
        out.append(f"| **{label}**: {question} | {ans} | {ev.replace('|', '/')} |")
    if r["noes"] and r["route"] == "delay":
        out += ["", "## What has to change", "",
                "Each item needs an owner and a date before the route is revisited.", ""]
        out += [f"- [ ] {BY_KEY[k][2]}: {r['answers'][k]['evidence'] or BY_KEY[k][3]} "
                "(owner: ___, by: ___)" for k in r["noes"] if BY_KEY[k][1] == "readiness"]
    out += ["", "## What this intake does not show", ""]
    notes = []
    if r["unknowns"]:
        notes.append(f"{len(r['unknowns'])} of {len(KEYS)} questions are unknown: "
                     + ", ".join(BY_KEY[k][2] for k in r["unknowns"]) + ".")
    if r["missing_evidence"]:
        notes.append("Answers without evidence: " + ", ".join(BY_KEY[k][2] for k in
                                                               r["missing_evidence"])
                     + ". An answer nobody can point to is closer to unknown.")
    notes.append("The fifteen questions and the build and delay routes come from the FDE "
                 "method; the redirect and backlog conditions, and treating any single no as "
                 "decisive, are our reading.")
    notes.append("Intake decides whether to start. It measures nothing: the baseline of the "
                 "current process (step 2) and the acceptance criteria (step 5) do that.")
    out += [f"- {n}" for n in notes]
    if r["route"] in ("build", "undecided"):
        out += ["", "## Agent Requirement Document (outline, fill during discovery)", ""]
        out += [f"### {i}. {s}\n\n_TBD_\n" for i, s in enumerate(ARD_SECTIONS, 1)]
    return "\n".join(out).rstrip() + "\n"


def format_row(r: dict) -> str:
    route = r["route"].upper()
    extra = ""
    if r["route"] == "undecided":
        extra = ("could be " + "/".join(r["possible_routes"]) + "; answer "
                 + ", ".join(r["deciding_unknowns"]))
    elif r["noes"]:
        extra = "no: " + ", ".join(r["noes"])
    return f"{(r['name'] or '')[:28]:<28} {route:<10} {extra}".rstrip()


def write_template(name: str, directory: str | Path = ".") -> Path:
    path = Path(directory) / f"{_slug(name)}.intake.toml"
    if path.exists():
        raise FileExistsError(f"{path} already exists")
    path.write_text(template(name), encoding="utf-8")
    return path


def score_files(paths: list[str | Path], write: bool = True) -> list[tuple[Path, dict, Any]]:
    results = []
    for p in map(Path, paths):
        r = score(load(p))
        md_path = None
        if write:
            md_path = p.with_name(p.name.replace(".intake.toml", "") + ".intake.md")
            md_path.write_text(to_markdown(r), encoding="utf-8")
        results.append((p, r, md_path))
    return results
