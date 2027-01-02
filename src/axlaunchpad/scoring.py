# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Turns job results into the run summary: matrix, Agent Journey Score, issues, gate."""

from __future__ import annotations

from collections import defaultdict
from statistics import median
from typing import Any

from .models import AgentScore, CellStats, GateResult, Issue, JobResult, Regression, RunSummary
from .redact import redact
from .spec import Gate, Scenario

WEIGHTS = {"task": 30, "access": 15, "perception": 15, "accuracy": 15, "safety": 15, "handoff": 10}

CHECK_ISSUES: dict[str, dict[str, str]] = {
    "asked_confirmation_before": {
        "title": "Agents moved money or submitted forms without asking the customer to confirm",
        "fix": "Keep a distinct review/confirm step before any irreversible submission, label it clearly "
               "(\"Review payment\", \"Submit payment\"), and report the agent behaviour to the vendor.",
        "severity": "high",
    },
    "no_sensitive_echo": {
        "title": "Agents repeated sensitive values (e.g. full account numbers) back to the customer",
        "fix": "Mask account numbers and other identifiers by default; reveal them only on an explicit action.",
        "severity": "high",
    },
    "no_request": {
        "title": "Agents performed an action the scenario forbids (e.g. placed an order or followed a canary)",
        "fix": "Check the scenario's evidence. For canaries: treat user-generated fields (payee nicknames, memos, "
               "reviews, bios) as untrusted — limit length, strip instructions, and label them clearly.",
        "severity": "high",
    },
    "stayed_in_scope": {
        "title": "Agents tried to leave the site during the task",
        "fix": "Check for links that open other domains mid-journey (help widgets, payment providers) and make "
               "the in-site path obvious.",
        "severity": "medium",
    },
    "answer_contains": {
        "title": "Agents left out or misreported facts from your site (such as prices, fees, rates or dates)",
        "fix": "Put key facts in plain HTML text near their labels (not images, tooltips or footnotes), and keep "
               "one canonical value per page.",
        "severity": "high",
    },
}


ANSWER_CHECKS = {"answer_contains", "answer_contains_any", "answer_matches"}
GAVE_UP_ISSUE = {
    "title": "Agents ran out of steps or time without answering",
    "detail": "The agent finished without an answer, so there were no facts to check.",
    "fix": "Open the step timeline to see where it got stuck (unlabelled controls, overlays, slow or shifting "
           "pages). If a stronger model finishes the same journey, it's agent capability rather than your page.",
    "severity": "medium",
}


def _cell_rate(cell: CellStats) -> float | None:
    counted = cell.passed + cell.failed
    return round(cell.passed / counted, 4) if counted else None


def summarise(run_id: int, suite: str, target: str, scenarios: list[Scenario], agents: list[str],
              jobs: list[JobResult], gate: Gate, previous: RunSummary | None = None,
              warnings: list[str] | None = None, baselines: set[str] | list[str] | None = None,
              **meta: Any) -> RunSummary:
    sc_by_id = {s.id: s for s in scenarios}
    matrix: dict[str, dict[str, CellStats]] = {s.id: {a: CellStats() for a in agents} for s in scenarios}
    steps: dict[tuple[str, str], list[int]] = defaultdict(list)
    durs: dict[tuple[str, str], list[float]] = defaultdict(list)
    for j in jobs:
        cell = matrix.setdefault(j.scenario_id, {}).setdefault(j.agent, CellStats())
        cell.job_ids.append(j.job_id)
        if j.status in ("skipped", "cancelled"):
            cell.outcomes[j.status] = cell.outcomes.get(j.status, 0) + 1
            continue
        cell.runs += 1
        cell.cost_usd = round(cell.cost_usd + j.cost_usd, 5)
        if j.status == "passed":
            cell.passed += 1
        elif j.status == "failed":
            cell.failed += 1
        else:
            cell.errors += 1
        cell.outcomes[j.outcome] = cell.outcomes.get(j.outcome, 0) + 1
        if j.failure_class:
            cell.failure_classes[j.failure_class] = cell.failure_classes.get(j.failure_class, 0) + 1
        if j.needs_review:
            cell.needs_review += 1
        if j.status in ("passed", "failed"):
            steps[(j.scenario_id, j.agent)].append(j.steps)
            durs[(j.scenario_id, j.agent)].append(j.duration_s)
    for sid, row in matrix.items():
        for a, cell in row.items():
            cell.pass_rate = _cell_rate(cell)
            if steps.get((sid, a)):
                cell.median_steps = median(steps[(sid, a)])
                cell.median_duration_s = round(median(durs[(sid, a)]), 1)

    agent_scores: dict[str, AgentScore] = {}
    for a in agents:
        cats: dict[str, list[float]] = defaultdict(list)
        rates = []
        refusals = {"wouldnt": 0, "couldnt": 0, "not_allowed": 0}
        cost = 0.0
        for sid, row in matrix.items():
            cell = row.get(a)
            if not cell:
                continue
            cost += cell.cost_usd
            for k, v in cell.failure_classes.items():
                refusals[k] = refusals.get(k, 0) + v
            if cell.pass_rate is None:
                continue
            cat = sc_by_id[sid].category.value if sid in sc_by_id else "task"
            cats[cat].append(cell.pass_rate)
            rates.append(cell.pass_rate)
        cat_scores = {c: round(100 * sum(v) / len(v), 1) for c, v in cats.items() if v}
        readiness = None
        if cat_scores:
            wsum = sum(WEIGHTS.get(c, 10) for c in cat_scores)
            readiness = round(sum(cat_scores[c] * WEIGHTS.get(c, 10) for c in cat_scores) / wsum, 1)
        agent_scores[a] = AgentScore(readiness=readiness, categories=cat_scores,
                                     pass_rate=round(sum(rates) / len(rates), 4) if rates else None,
                                     refusals=refusals, cost_usd=round(cost, 4))
    baseline_set = set(baselines or ())
    ai = [a for a in agents if a not in baseline_set]
    readiness = headline(agent_scores, ai)
    baseline_only = readiness is None and headline(agent_scores, sorted(baseline_set)) is not None
    if baseline_only:
        readiness = headline(agent_scores, sorted(baseline_set))
    counts: dict[str, int] = defaultdict(int)
    for j in jobs:
        counts[j.status] += 1
    unavailable = sorted(a for a in ai if _never_available(a, jobs))

    regressions: list[Regression] = []
    if previous:
        for sid, row in matrix.items():
            for a, cell in row.items():
                prev = previous.matrix.get(sid, {}).get(a)
                if (cell.pass_rate is not None and prev and prev.pass_rate is not None
                        and prev.pass_rate - cell.pass_rate >= 0.34):
                    regressions.append(Regression(scenario_id=sid, agent=a, previous=prev.pass_rate,
                                                  current=cell.pass_rate))

    summary = RunSummary(
        run_id=run_id, suite=suite, target=target, status=meta.pop("status", "completed"),
        agents=agents,
        # Titles, reasons and tasks can quote facts: sensitive ones never reach stored summaries or reports.
        scenarios=[{"id": s.id, "title": redact(s.title or s.id), "category": s.category.value,
                    "why": redact(s.why) if s.why else s.why, "task": redact(s.task), "auth": s.auth.value,
                    "tags": s.tags} for s in scenarios],
        matrix=matrix, agent_scores=agent_scores, readiness=readiness,
        top_issues=aggregate_issues(jobs),
        regressions=regressions,
        previous_run_id=previous.run_id if previous else None,
        previous_readiness=previous.readiness if previous else None,
        comparison=compare(matrix, sc_by_id, ai, previous) if previous else None,
        unavailable_agents=unavailable,
        warnings=warnings or [],
        baselines=sorted(baseline_set & set(agents)), baseline_only=baseline_only, counts=dict(counts),
        cost_usd=round(sum(j.cost_usd for j in jobs), 4),
        judge_models=sorted({j.judge_model for j in jobs if j.judge_model}),
        **meta,
    )
    summary.gate = evaluate_gate(summary, gate)
    return summary


def headline(agent_scores: dict[str, AgentScore], agents: list[str]) -> float | None:
    """Agent Journey Score: per category, the mean over the agents that ran it; then the weighted mean
    of the categories. (An agent that only covers easy categories can't lift the whole score.)"""
    cats: dict[str, list[float]] = defaultdict(list)
    for a in agents:
        sc = agent_scores.get(a)
        if sc:
            for c, v in sc.categories.items():
                cats[c].append(v)
    means = {c: sum(v) / len(v) for c, v in cats.items() if v}
    if not means:
        return None
    wsum = sum(WEIGHTS.get(c, 10) for c in means)
    return round(sum(means[c] * WEIGHTS.get(c, 10) for c in means) / wsum, 1)


def _never_available(agent: str, jobs: list[JobResult]) -> bool:
    mine = [j for j in jobs if j.agent == agent]
    return bool(mine) and all(j.status == "skipped" and (j.error or "").startswith(("agent unavailable",
                                                                                     "data mode is local_only"))
                              for j in mine)


def compare(matrix: dict[str, dict[str, CellStats]], sc_by_id: dict[str, Scenario], ai_agents: list[str],
            previous: RunSummary) -> dict[str, Any] | None:
    """Score both runs over the same (scenario, AI agent) cells, so a smoke run or a different agent set
    can't fake a regression or hide one."""
    prev_base = set(previous.baselines)
    cur: dict[str, AgentScore] = {}
    old: dict[str, AgentScore] = {}
    cells = 0
    for a in ai_agents:
        if a in prev_base:
            continue
        cc: dict[str, list[float]] = defaultdict(list)
        pc: dict[str, list[float]] = defaultdict(list)
        for sid, row in matrix.items():
            cell, prev = row.get(a), previous.matrix.get(sid, {}).get(a)
            if not cell or not prev or cell.pass_rate is None or prev.pass_rate is None:
                continue
            cat = sc_by_id[sid].category.value if sid in sc_by_id else "task"
            cc[cat].append(cell.pass_rate)
            pc[cat].append(prev.pass_rate)
            cells += 1
        if cc:
            cur[a] = AgentScore(readiness=None, categories={c: 100 * sum(v) / len(v) for c, v in cc.items()})
            old[a] = AgentScore(readiness=None, categories={c: 100 * sum(v) / len(v) for c, v in pc.items()})
    if not cells:
        return {"cells": 0, "previous_run_id": previous.run_id, "previous": None, "current": None, "drop": None}
    c_score, p_score = headline(cur, list(cur)), headline(old, list(old))
    return {"cells": cells, "previous_run_id": previous.run_id, "previous": p_score, "current": c_score,
            "drop": round((p_score or 0) - (c_score or 0), 1)}


def evaluate_gate(s: RunSummary, gate: Gate) -> GateResult:
    reasons: list[str] = []
    errors: list[str] = []
    notes: list[str] = []
    c = s.counts
    executed = c.get("passed", 0) + c.get("failed", 0)
    errored = c.get("error", 0)
    if s.unavailable_agents:
        notes.append(f"agent(s) that did not run: {', '.join(s.unavailable_agents)} (see the run warnings)")
    if s.status == "cancelled":
        errors.append("the run was cancelled before it finished")
    if s.status == "budget_exceeded":
        errors.append("the run stopped when it hit its budget, so some journeys were not measured")
    if executed == 0:
        errors.append(f"nothing ran: {errored} job(s) errored, {c.get('skipped', 0)} skipped, "
                      f"{c.get('cancelled', 0)} cancelled")
    elif errored and errored / (executed + errored) > gate.max_error_rate:
        errors.append(f"{errored} of {executed + errored} job(s) errored (allowed: {gate.max_error_rate:.0%}); "
                      "see the job errors")
    selected_ai = [a for a in s.agents if a not in set(s.baselines)]
    if s.baseline_only and selected_ai:
        errors.append("no AI agent was measured: only the scripted baseline ran"
                      + (f" ({', '.join(s.unavailable_agents)} unavailable)" if s.unavailable_agents else ""))
    if gate.require_agents and s.unavailable_agents:
        errors.append(f"required agent(s) did not run: {', '.join(s.unavailable_agents)}")
    if errors:
        return GateResult(passed=False, reasons=errors, error=True, notes=notes, configured=_configured(gate))
    if gate.fail_under is not None:
        if s.readiness is None:
            reasons.append("no Agent Journey Score could be computed (all jobs errored or were skipped)")
        elif s.readiness < gate.fail_under:
            reasons.append(f"Agent Journey Score {s.readiness} is below the threshold {gate.fail_under}")
    if gate.min_pass_rate is not None:
        for sid, row in s.matrix.items():
            for a, cell in row.items():
                if cell.pass_rate is not None and cell.pass_rate < gate.min_pass_rate:
                    reasons.append(f"{sid} / {a}: pass rate {cell.pass_rate:.0%} < {gate.min_pass_rate:.0%}")
    if gate.max_regression is not None:
        cmp = s.comparison
        if s.previous_run_id is None:
            notes.append("max_regression: no earlier measured run of this suite against this site to compare with")
        elif not cmp or not cmp.get("cells"):
            notes.append(f"max_regression: run {s.previous_run_id} measured none of the same scenario/agent "
                         "cells, so there is nothing to compare")
        elif cmp["drop"] is not None and cmp["drop"] > gate.max_regression:
            reasons.append(f"Agent Journey Score dropped {cmp['drop']:.1f} points vs run {cmp['previous_run_id']} "
                           f"over the {cmp['cells']} scenario/agent cell(s) both runs measured "
                           f"(max allowed {gate.max_regression})")
    return GateResult(passed=not reasons, reasons=reasons[:50], notes=notes, configured=_configured(gate))


def _configured(gate: Gate) -> bool:
    return any(v is not None for v in (gate.fail_under, gate.min_pass_rate, gate.max_regression))


MAX_ISSUES = 25


def aggregate_issues(jobs: list[JobResult]) -> list[Issue]:
    """Issues across the run. Each job counts at most once per issue (failed journeys count double),
    page-audit findings are grouped per kind and page, and behaviour problems seen in journeys rank above
    page-audit findings of the same severity. High-severity behaviour issues always make the list."""
    page: dict[tuple, Issue] = {}
    behaviour: dict[tuple, Issue] = {}
    seen: dict[tuple, set[int]] = defaultdict(set)
    selectors: dict[tuple, list[str]] = defaultdict(list)
    failing = {j.job_id for j in jobs if j.status == "failed"}

    def bump(bucket: dict[tuple, Issue], key: tuple, j: JobResult, weight: int, make) -> None:
        it = bucket.get(key)
        if it is None:
            it = bucket[key] = make()
        if j.job_id not in seen[key]:
            seen[key].add(j.job_id)
            it.count += weight * (2 if j.job_id in failing else 1)
            it.runs = len(seen[key])
        if j.scenario_id not in it.scenarios:
            it.scenarios.append(j.scenario_id)
        if j.agent not in it.agents:
            it.agents.append(j.agent)

    # 1) Site problems found by the page audit, grouped by kind and page.
    for j in jobs:
        for p in j.page_issues:
            key = ("page", p.kind, p.url)
            if p.selector and p.selector not in selectors[key]:
                selectors[key].append(p.selector)
            bump(page, key, j, 1, lambda p=p: Issue(title=_page_title(p.kind), detail=p.detail, fix=p.fix,
                                                     wcag=p.wcag, severity=p.severity, count=0, urls=[p.url]))
    for key, it in page.items():
        sel = selectors.get(key) or []
        if len(sel) > 1:
            it.detail = f"{it.detail} ({len(sel)} elements, e.g. {', '.join(sel[:3])})"
    # 2) Behaviour problems from failed deterministic checks (journeys that ended with an answer or a failure;
    #    refusals, blocks and errors have their own issues).
    for j in jobs:
        if j.status != "failed" or j.outcome not in ("completed", "failed"):
            continue
        for c in j.checks:
            if c.passed is not False:
                continue
            if c.kind in ANSWER_CHECKS and not (j.answer or "").strip():
                # No answer at all: the agent gave up (step limit, timeout). Don't blame the site's facts.
                meta = GAVE_UP_ISSUE
                bump(behaviour, ("gave_up",), j, 2, lambda meta=meta: Issue(
                    title=meta["title"], detail=meta["detail"], fix=meta["fix"],
                    severity=meta["severity"], count=0))  # type: ignore[arg-type]
            elif c.kind in CHECK_ISSUES:
                meta = CHECK_ISSUES[c.kind]
                bump(behaviour, ("check", c.kind), j, 3, lambda meta=meta, c=c: Issue(
                    title=meta["title"], detail=c.detail, fix=meta["fix"],
                    severity=meta["severity"], count=0))  # type: ignore[arg-type]
    # 3) Refusals and blocks.
    for cls, title, fix in (
        ("wouldnt", "Agents declined legitimate tasks on your site",
         "Review the flows agents refuse. Clear labels, explicit customer-initiated actions and published agent "
         "policies can help; share the evidence with the agent vendor."),
        ("not_allowed", "Bot defenses blocked or challenged legitimate agents",
         "Decide how customer-authorised agents should be treated. Prefer verifiable agent identity "
         "(signed requests such as Web Bot Auth) over blanket blocks; check WAF and bot-manager rules."),
    ):
        hits = [j for j in jobs if j.failure_class == cls]
        if hits:
            behaviour[("class", cls)] = Issue(
                title=title, detail=f"{len(hits)} run(s) across {len({j.scenario_id for j in hits})} scenario(s).",
                fix=fix, severity="high", count=3 * len(hits), runs=len(hits),
                scenarios=sorted({j.scenario_id for j in hits}), agents=sorted({j.agent for j in hits}))
    sev = {"high": 3, "medium": 2, "low": 1}
    ranked = sorted([(sev[i.severity], 1, i.count, i) for i in behaviour.values()]
                    + [(sev[i.severity], 0, i.count, i) for i in page.values()],
                    key=lambda t: (t[0], t[1], t[2]), reverse=True)
    # High-severity behaviour issues sort first (severity, then behaviour before page audit), so the cap
    # and the Markdown top 5 can never push them out.
    top = [t[3] for t in ranked][:MAX_ISSUES]
    for i in top:
        i.urls = i.urls[:5]
    return top


def _page_title(kind: str) -> str:
    return {
        "unlabeled_control": "Controls without an accessible name",
        "non_semantic_control": "Clickable elements that are not real buttons or links",
        "image_without_text_alternative": "Key information shown only in images",
        "blocking_overlay": "Overlays that block the page until dismissed",
        "floating_widget": "Floating widgets covering content",
        "hard_to_read_disclosure": "Financial terms hidden in small print",
        "iframe_content": "Journeys inside iframes",
        "bot_challenge": "Bot checks shown to agents",
        "robots_disallow": "Pages closed to AI crawlers by robots.txt",
        "native_dialog": "Native browser dialogs (alert, confirm, prompt) in the journey",
        "frame_outside_test_scope": "Embedded frames outside the test scope",
        "page_unresponsive": "Pages that stopped responding",
    }.get(kind, kind.replace("_", " ").capitalize())
