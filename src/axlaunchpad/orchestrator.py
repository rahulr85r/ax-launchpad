# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Run lifecycle: validate -> authorise -> expand jobs -> (workers run them) -> finalise and report."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select, update

from .agents import UnknownAgent, agent_model_ref, build_agent, is_baseline
from .budget import budget_info, estimate_run
from .config import get_config
from .db import Job, Run, SuiteRow, Target, audit, get_setting, kill_switch_on, session, set_setting, utcnow
from .judge import choose_judge
from .models import JobResult, RunSummary
from .scoring import summarise
from .spec import ResolvedSuite, SpecError, Suite, parse_suite, resolve_suite, suite_to_yaml
from .verification import (
    authorization_text,
    get_or_create_target,
    instructions,
    is_target_usable,
    is_unauthorised,
    origin_of,
    scenario_writes,
    scope_for_target,
    steps_outside_scope,
)


class RunRefused(Exception):
    """Raised when a run may not start (verification, budget, kill switch, bad input)."""

    def __init__(self, message: str, code: int = 400) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class Plan:
    suite: Suite
    resolved: ResolvedSuite
    agents: list[str]
    scenarios: list[str]
    runs: int
    estimate: dict[str, Any]
    warnings: list[str]


def plan(suite: Suite, agents: list[str] | None = None, scenarios: list[str] | None = None,
         runs: int | None = None) -> Plan:
    resolved = resolve_suite(suite)
    warnings = list(resolved.warnings)
    agent_names = agents or suite.agents or list(get_setting("default_agents", []) or [])
    if not agent_names:
        raise SpecError("no agents selected: list them under `agents:` in the suite or pass --agents")
    seen: list[str] = []
    for a in agent_names:
        if a not in seen:
            seen.append(a)
    built = {}
    for a in seen:
        try:
            built[a] = build_agent(a)
        except UnknownAgent as e:
            raise SpecError(str(e)) from None
    selected = resolved.scenarios
    if scenarios:
        unknown = [s for s in scenarios if s not in {x.id for x in selected}]
        ro = [s for s in unknown if s in resolved.skipped_read_only]
        if ro:
            raise SpecError(f"scenario(s) {', '.join(ro)} sign in or submit data, so a read-only test skips them")
        missing = [s for s in unknown if s in resolved.skipped_missing_facts]
        if missing:
            raise SpecError("scenario(s) skipped because facts are missing: " + "; ".join(
                f"{s} needs {', '.join(resolved.skipped_missing_facts[s])}" for s in missing))
        if unknown:
            raise SpecError(f"unknown scenario(s): {', '.join(unknown)}")
        selected = [s for s in selected if s.id in scenarios]
    needs: list[str] = []
    if not suite.auth.login and not suite.auth.storage_state:
        needs = [s.id for s in selected if s.auth.value in ("session", "handoff")]
        if needs:
            warnings.append(f"{len(needs)} scenario(s) need a signed-in customer ({', '.join(needs[:4])}"
                            f"{'…' if len(needs) > 4 else ''}) but the suite has no auth.login recipe; "
                            "they will be skipped. Add auth.login in the suite YAML.")
    if suite.target.read_only:
        ro = [(s.id, w) for s in selected if s.id not in needs and (w := scenario_writes(s))]
        if ro or resolved.skipped_read_only:
            names = [resolved.titles.get(i, i) for i, _ in ro] + [
                resolved.titles.get(i, i) for i in resolved.skipped_read_only if not scenarios or i in scenarios]
            if names:
                warnings.append(f"read-only run: {len(names)} journey(s) sign in or submit data and will be "
                                f"skipped ({', '.join(names[:4])}{'…' if len(names) > 4 else ''})")
            needs = [*needs, *(i for i, _ in ro)]
        if suite.auth.storage_state or suite.auth.login:
            warnings.append("read-only run: the suite's auth.storage_state and auth.login are not used (read-only "
                            "runs never sign in, and the simulated customer refuses to)")
    if runs is not None and not 1 <= runs <= 20:
        raise SpecError("runs must be between 1 and 20")
    n_by_agent: dict[str, int] = {}
    judged = 0
    for a, agent in built.items():
        ok, why = agent.available()
        if not ok:
            warnings.append(f"agent {a} is unavailable and will be skipped: {why}")
        n = 0
        for sc in selected:
            if sc.id in needs:
                continue  # skipped at run time: costs nothing, takes no time
            if agent.supports(sc)[0]:
                reps = runs or sc.runs or suite.defaults.runs
                n += reps
                if ok and (sc.expect or sc.must_not):
                    judged += reps
        n_by_agent[a] = n if ok else 0
        billed_by = getattr(agent, "external_billing", None)
        if ok and n and billed_by:
            warnings.append(f"agent {a} is billed by {billed_by}, outside AX Launchpad budgets and estimates; "
                            "max_steps and timeout_s bound it")
        if ok and n == 0 and selected:
            warnings.append(f"agent {a} supports none of the selected scenarios (e.g. it can't sign in or "
                            "submit forms); it will show as n/a")
    models = {a: agent_model_ref(ag) or "" for a, ag in built.items()}
    jm = choose_judge(None)
    est = estimate_run(n_by_agent, models, judged, jm, parallel=_jobs_at_once(suite))
    if judged and not jm:
        from .judge import no_judge_reason

        warnings.append(f"{no_judge_reason()}: plain-English criteria will be marked 'unjudged'")
    return Plan(suite=suite, resolved=resolved, agents=seen, scenarios=[s.id for s in selected],
                runs=runs or 0, estimate=est, warnings=warnings)


def _jobs_at_once(suite: Suite) -> int:
    """How many of a run's jobs go side by side, for the time estimate: the target's limit (2 unless its scope
    says otherwise; 1 for a read-only run or a site not yet authorised) and, in the server, its worker slots.
    Reads only what is stored: no network."""
    limit = 1 if suite.target.read_only else 2
    if not suite.target.read_only:
        try:
            origin = origin_of(suite.target.base_url)
        except ValueError:
            origin = None
        if origin:
            with session() as s:
                t = s.scalar(select(Target).where(Target.origin == origin))
                if t is not None:
                    usable = t.verification_status in ("verified", "exempt", "allowlisted", "attested")
                    limit = scope_for_target(t).max_concurrency if usable else 1
    workers = get_config().server.embedded_workers
    return max(1, min(limit, workers) if workers else limit)


def create_run(suite: Suite, actor: str, trigger: str = "cli", agents: list[str] | None = None,
               scenarios: list[str] | None = None, runs: int | None = None, suite_id: int | None = None,
               schedule_id: int | None = None, force_budget: bool = False) -> int:
    if kill_switch_on():
        raise RunRefused("the kill switch is on; an admin must turn it off before runs can start", 409)
    p = plan(suite, agents, scenarios, runs)
    allowlist = get_setting("allowlist", []) or []
    read_only = suite.target.read_only
    target = get_or_create_target(suite.target.base_url, suite.target.name, actor, allowlist, read_only=read_only)
    ok, why = is_target_usable(target, allowlist, read_only=read_only)
    if not ok:
        raise RunRefused(refusal_help(target.origin, target.token, why), 403)
    authorization = authorization_text(target, allowlist, read_only)
    p.warnings.extend(scope_warnings(p, target, allowlist))
    info = budget_info()
    # Free runs (scripted baselines, local models) never spend, so an exhausted or $0 budget doesn't block them.
    # Agents billed by their vendor (Nova Act) are not free: an exhausted budget blocks them too.
    external = [a for a in p.agents if getattr(_safe_build(a), "external_billing", None)]
    if info["remaining_usd"] <= 0 and (p.estimate["est_cost_usd"] > 0 or external) and not force_budget:
        raise RunRefused("today's budget is used up; it resets at 00:00 UTC or an admin can raise it", 429)
    sc_by_id = {s.id: s for s in p.resolved.scenarios}
    with session() as s:
        run = Run(suite_id=suite_id, suite_name=suite.suite, suite_yaml=suite_to_yaml(suite),
                  target_origin=target.origin, status="queued", trigger=trigger, created_by=actor,
                  schedule_id=schedule_id,
                  options={"agents": p.agents, "scenarios": p.scenarios, "runs": runs,
                           "warnings": p.warnings, "estimate": p.estimate,
                           "titles": {i: p.resolved.titles.get(i, i) for i in p.scenarios},
                           "authorization": authorization, "read_only": read_only})
        s.add(run)
        s.flush()
        n = 0
        for sid in p.scenarios:
            sc = sc_by_id[sid]
            reps = runs or sc.runs or suite.defaults.runs
            for a in p.agents:
                for rep in range(1, reps + 1):
                    s.add(Job(run_id=run.id, scenario_id=sid, agent=a, repetition=rep, target_origin=target.origin))
                    n += 1
        run.total_jobs = n
        run_id = run.id
    audit(actor, "run.start", "run", run_id, suite=suite.suite, jobs=n, trigger=trigger)
    return run_id


def scope_warnings(p: Plan, target: Any, allowlist: list[str]) -> list[str]:
    """Journeys whose setup or teardown requests fall outside the target's authorised paths (declared in the
    well-known file, or named by an attestation): the runner skips them."""
    if is_unauthorised(target, allowlist):
        return []  # read-only on a site nobody authorised: setup and teardown are skipped anyway
    scope = scope_for_target(target)
    out = [(s.id, w) for s in p.resolved.scenarios if s.id in p.scenarios and (w := steps_outside_scope(s, scope))]
    if not out:
        return []
    return [f"{len(out)} journey(s) send setup or teardown requests outside the paths {target.origin} is authorised "
            f"for ({', '.join(scope.allowed_paths[:5])}) and will be skipped: "
            + "; ".join(f"{i} ({', '.join(w[:2])})" for i, w in out[:4]) + ("…" if len(out) > 4 else "")]


def run_authorization(created: str | None, jobs: list[JobResult]) -> tuple[str | None, list[str]]:
    """The report's "Authorised by" line: what the jobs actually ran under (each decides it when it starts, and
    a verification can expire or an attestation be revoked while a run waits), plus a warning when that isn't
    what the run was created under."""
    ran = list(dict.fromkeys(j.authorization for j in jobs if j.authorization))
    if not ran:
        return created, []
    text = ran[0] if len(ran) == 1 else "jobs ran under different authorisations: " + " / ".join(
        f"({n}) {a}" for n, a in enumerate(ran[:4], 1))
    if ran == [created]:
        return text, []
    return text, [f"The site's authorisation changed after this run was created (it was: {created or 'unknown'}). "
                  "The report shows what the jobs ran under."]


def refusal_help(origin: str, token: str, why: str) -> str:
    """Why a site can't be tested yet and every way to fix it (plain text)."""
    ins = instructions(origin, token)
    if ins.get("private"):
        return (f"{why}.\n{origin} is a private or local address, so DNS, file and header verification can't "
                f"work. An admin adds it to the allowlist:\n  axl settings set allowlist '[\"{ins['allowlist']}\"]'"
                "   (or Settings in the web UI)")
    lines = [f"{why}.", "Do ONE of these (docs/PROTECTIONS.md explains each):",
             f"  DNS:    {ins['dns']}", f"  File:   {ins['well_known']}", f"  Header: {ins['header']}",
             f"  then run `axl verify {origin}` (or press Verify in the UI)"]
    if ins.get("attest"):
        lines.append(f"  Attest: {ins['attest']}")
    if ins.get("read_only"):
        lines.append(f"  Or test it read-only: {ins['read_only']}")
    return "\n".join(lines)


def _safe_build(name: str) -> Any:
    try:
        return build_agent(name)
    except Exception:  # noqa: BLE001
        return None


def create_run_for_suite_row(suite_id: int, actor: str, trigger: str, **kw: Any) -> int:
    with session() as s:
        row = s.get(SuiteRow, suite_id)
        if row is None:
            raise RunRefused("suite not found", 404)
        text = row.yaml
    suite = parse_suite(text)
    return create_run(suite, actor, trigger=trigger, suite_id=suite_id, **kw)


def run_progress(run_id: int) -> dict[str, int]:
    with session() as s:
        rows = dict(s.execute(select(Job.status, func.count()).where(Job.run_id == run_id)
                              .group_by(Job.status)).all())
    total = sum(rows.values())
    done = sum(v for k, v in rows.items() if k not in ("queued", "claimed", "running"))
    return {"done": done, "total": total, **rows}


def jobs_for_run(run_id: int) -> list[JobResult]:
    out = []
    with session() as s:
        for j in s.scalars(select(Job).where(Job.run_id == run_id).order_by(Job.id)):
            if j.result and "job_id" in j.result:
                out.append(JobResult.model_validate(j.result))
            elif j.status in ("error", "cancelled", "skipped"):
                out.append(JobResult(job_id=j.id, run_id=j.run_id, scenario_id=j.scenario_id, agent=j.agent,
                                     repetition=j.repetition, status=j.status, outcome="error",  # type: ignore[arg-type]
                                     error=(j.result or {}).get("error")))
    return out


def previous_summary(run: Run) -> RunSummary | None:
    """The latest earlier run that actually measured AI agents, of the same suite against the same environment
    (staging and production never baseline each other). Broken, baseline-only and could-not-measure runs are
    skipped, so they can't hide a regression; scoring then compares only the cells both runs measured."""
    with session() as s:
        rows = s.scalars(select(Run).where(Run.suite_name == run.suite_name, Run.target_origin == run.target_origin,
                                           Run.id < run.id, Run.status == "completed",
                                           Run.summary.is_not(None), Run.readiness.is_not(None))
                         .order_by(Run.id.desc()).limit(20)).all()
        for prev in rows:
            try:
                summ = RunSummary.model_validate(prev.summary)
            except Exception:  # noqa: BLE001
                continue
            if summ.baseline_only or (summ.gate and summ.gate.error):
                continue
            return summ
    return None


def maybe_finalize(run_id: int) -> RunSummary | None:
    """Finalise the run once no job is pending. Safe to call from many workers."""
    with session() as s:
        run = s.get(Run, run_id)
        if run is None or run.summary is not None or run.status == "finalizing":
            return None
        pending = s.scalar(select(func.count()).select_from(Job).where(
            Job.run_id == run_id, Job.status.in_(("queued", "claimed", "running"))))
        if pending:
            return None
        prev_status = run.status
        # Optimistic claim so only one worker finalises.
        res = s.execute(update(Run).where(Run.id == run_id, Run.status == prev_status, Run.summary.is_(None))
                        .values(status="finalizing"))
        if res.rowcount != 1:
            return None
    try:
        return _finalize(run_id, prev_status)
    except Exception:
        with session() as s:
            row = s.get(Run, run_id)
            if row and row.status == "finalizing":
                row.status = "failed"
                row.finished_at = utcnow()
        raise


def _finalize(run_id: int, prev_status: str) -> RunSummary:
    with session() as s:
        run = s.get(Run, run_id)
        s.expunge(run)
    suite = parse_suite(run.suite_yaml)
    resolved = resolve_suite(suite)
    jobs = jobs_for_run(run_id)
    opts = run.options or {}
    scenarios = [sc for sc in resolved.scenarios if sc.id in set(opts.get("scenarios") or [])] or resolved.scenarios
    agents = opts.get("agents") or suite.agents
    # Finalising may run in a process that never ran a job (the server, the CLI), so register the
    # suite's sensitive facts here too: summaries and on-disk reports quote scenario tasks.
    from .runner import _register_sensitive_facts

    _register_sensitive_facts(suite)
    budget_hit = any(j.error and j.error.startswith("budget:") for j in jobs)
    authorization, auth_warnings = run_authorization(opts.get("authorization"), jobs)
    status = "cancelled" if prev_status == "cancelled" else ("budget_exceeded" if budget_hit else "completed")
    finished = utcnow()
    started = run.started_at or run.created_at
    summary = summarise(
        run_id, suite.suite, run.target_origin, scenarios, agents, jobs, suite.gate,
        previous=previous_summary(run), warnings=[*opts.get("warnings", []), *auth_warnings], status=status,
        baselines={a for a in agents if is_baseline(a)},
        trigger=run.trigger, started_at=started.isoformat() + "Z", finished_at=finished.isoformat() + "Z",
        duration_s=round((finished - started).total_seconds(), 1),
        authorization=authorization, read_only=bool(opts.get("read_only")),
    )
    data = json.loads(summary.model_dump_json())
    with session() as s:
        row = s.get(Run, run_id)
        row.status = status
        row.finished_at = finished
        row.summary = data
        row.readiness = summary.readiness
        row.gate_passed = summary.gate.passed if summary.gate else None
        row.cost_usd = summary.cost_usd
    try:
        from .reports import write_reports

        write_reports(run_id, summary, jobs)
    except Exception:  # noqa: BLE001 - reports can be regenerated with `axl report`
        pass
    try:
        from .alerts import send_run_alerts

        send_run_alerts(run_id, summary)
    except Exception:  # noqa: BLE001
        pass
    return summary


def cancel_run(run_id: int, actor: str) -> None:
    with session() as s:
        run = s.get(Run, run_id)
        if run is None:
            raise RunRefused("run not found", 404)
        if run.status not in ("queued", "running"):
            return  # finished, or finalizing: every job has already ended, so there's nothing to cancel
        # Compare-and-set, so a cancel can't race a worker that is claiming the run for finalising.
        res = s.execute(update(Run).where(Run.id == run_id, Run.status.in_(("queued", "running")))
                        .values(status="cancelled"))
        if res.rowcount != 1:
            return
        for j in s.scalars(select(Job).where(Job.run_id == run_id, Job.status.in_(("queued", "claimed")))):
            j.status = "cancelled"
            j.finished_at = utcnow()
    audit(actor, "run.cancel", "run", run_id)
    # Running jobs notice via heartbeat; the last one finalises. If none are running, finalise now.
    maybe_finalize(run_id)


def set_kill_switch(on: bool, actor: str) -> int:
    """Turn the kill switch on/off. On: no new runs or jobs start, every active run is cancelled
    (queued jobs immediately; running jobs stop at their next heartbeat). Returns runs cancelled."""
    set_setting("kill_switch", on)
    audit(actor, "kill_switch.on" if on else "kill_switch.off", "settings", None)
    if not on:
        return 0
    with session() as s:
        active = [r.id for r in s.scalars(select(Run).where(Run.status.in_(("queued", "running"))))]
    for rid in active:
        cancel_run(rid, actor)
    return len(active)


def get_config_for_ui() -> dict[str, Any]:
    cfg = get_config()
    return {"network_type": cfg.network_type}
