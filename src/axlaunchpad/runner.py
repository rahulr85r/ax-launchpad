# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Runs one job (scenario x agent x repetition) end to end and stores its evidence."""

from __future__ import annotations

import asyncio
import json
import time
import traceback
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
from sqlalchemy import select

from . import RUN_HEADER, user_agent_suffix
from .agents import agent_model_ref, build_agent
from .agents.base import AgentContext, AgentResult, Cancelled, EventLog, StepLimit, build_task_prompt
from .browser import (
    BrowserPool,
    BrowserSession,
    clear_recordings,
    collect_recordings,
    recording_kinds,
    recording_label,
)
from .budget import BudgetExceeded, BudgetGuard
from .checks import Trace, evaluate
from .config import get_config
from .db import Job, Run, Target, get_setting, kill_switch_on, session, utcnow
from .judge import choose_judge, judge
from .models import JobResult
from .redact import redact
from .responder import LoginFailed, SimulatedHuman, perform_login, render_credentials
from .spec import AuthConfig, AuthMode, Scenario, SetupStep, SpecError, parse_suite, resolve_suite
from .verification import (
    Scope,
    authorization_text,
    host_of,
    is_loopback_host,
    is_private_host,
    is_target_usable,
    is_unauthorised,
    origin_allowlisted,
    scenario_writes,
    scope_for_run,
    steps_outside_scope,
)


class JobAbort(Exception):
    def __init__(self, status: str, message: str) -> None:
        super().__init__(message)
        self.status = status


def _base_result(job: Job, **kw: Any) -> JobResult:
    return JobResult(job_id=job.id, run_id=job.run_id, scenario_id=job.scenario_id, agent=job.agent,
                     repetition=job.repetition, network_type=get_config().network_type, **kw)


async def _http_steps(steps: list[SetupStep], scope: Scope, run_tag: str, identify: bool) -> list[str]:
    notes = []
    origin = scope.origin
    headers = {"User-Agent": f"AXLaunchpad-setup {user_agent_suffix()}"}
    if identify:
        headers[RUN_HEADER] = run_tag
    async with httpx.AsyncClient(timeout=15, follow_redirects=False, headers=headers) as c:
        for st in steps:
            h = st.http
            if not scope.allows_url(origin + h.path):  # checked before the job starts; never send one anyway
                raise JobAbort("skipped", f"{h.method} {h.path[:200]} is outside the target's authorised paths")
            # Only the status matters: the body is never read, so a huge or endless response can't
            # exhaust the worker's memory.
            async with c.stream(h.method, origin + h.path, json=h.json_body) as r:
                status = r.status_code
            notes.append(f"{h.method} {h.path} -> {status}")
            if status >= 400:
                raise JobAbort("error", f"setup step {h.method} {h.path} returned HTTP {status}")
    return notes


async def run_job(job_id: int, pool: BrowserPool, worker_id: str) -> JobResult:
    with session() as s:
        job = s.get(Job, job_id)
        run = s.get(Run, job.run_id) if job else None
        if job is None or run is None:
            raise ValueError(f"job {job_id} not found")
        if job.status == "cancelled" or run.status == "cancelled":
            job.status = "cancelled"
            job.finished_at = job.finished_at or utcnow()
            return _base_result(job, status="cancelled", outcome="error", error="run cancelled")  # type: ignore[arg-type]
        job.status = "running"
        job.started_at = utcnow()
        job.heartbeat_at = utcnow()
        if run.status == "queued":
            run.status = "running"
            run.started_at = run.started_at or utcnow()
        s.flush()  # persist before detaching: expunged objects' pending changes are not flushed
        s.expunge(job)
        s.expunge(run)
        target = s.scalar(select(Target).where(Target.origin == run.target_origin))
        if target is not None:
            s.expunge(target)

    cancelled = {"flag": False}
    meta: dict[str, Any] = {}  # what _execute learnt before it stopped (the authorisation the job ran under)
    hb = asyncio.create_task(_heartbeat(job.id, run.id, cancelled))
    try:
        task = asyncio.create_task(_execute(job, run, target, pool, cancelled, meta))
        result = await _supervise(task, cancelled, _hard_limit_s(run, job))
    except JobAbort as e:
        result = _base_result(job, status=e.status, outcome="error", error=redact(str(e)),  # type: ignore[arg-type]
                              authorization=meta.get("authorization"))
        _attach_recordings(job, result)
    except Exception as e:  # noqa: BLE001 - never lose a job silently
        result = _base_result(job, status="error", outcome="error",
                              error=redact(f"internal error: {type(e).__name__}: {e}"),
                              authorization=meta.get("authorization"))
        result.events = []
        (_evidence_dir(job)).mkdir(parents=True, exist_ok=True)
        (_evidence_dir(job) / "internal_error.txt").write_text(redact(traceback.format_exc()), encoding="utf-8")
        _attach_recordings(job, result)
    finally:
        hb.cancel()
    try:
        _store(job.id, result)
    except Exception as e:  # noqa: BLE001 - a result that can't be stored must still close the job
        result = _base_result(job, status="error", outcome="error",
                              error=redact(f"could not store the job result: {type(e).__name__}: {e}")[:500])
        _store(job.id, result)
    return result


CANCEL_GRACE_S = 15   # agents stop between steps; after this the job task is cancelled outright
ABORT_WAIT_S = 30     # how long a cancelled job task gets to close its browser


def _hard_limit_s(run: Run, job: Job) -> float:
    """Wall-clock limit for the whole job: the scenario timeout plus room for login, evidence and judging."""
    try:
        suite = parse_suite(run.suite_yaml)
        sc = next((x for x in resolve_suite(suite).scenarios if x.id == job.scenario_id), None)
        timeout = (sc.timeout_s if sc and sc.timeout_s else None) or suite.defaults.timeout_s
    except Exception:  # noqa: BLE001
        timeout = 300
    return float(timeout) + 300


async def _supervise(task: asyncio.Task, cancelled: dict[str, bool], hard_s: float) -> JobResult:
    """Wait for the job, but stop it when the run is cancelled, the kill switch is on, or it overruns
    (a page that busy-loops can wedge browser calls; cancelling the task closes the browser)."""
    t0 = time.monotonic()
    cancel_seen: float | None = None
    while True:
        done, _ = await asyncio.wait({task}, timeout=1.0)
        if done:
            return task.result()
        now = time.monotonic()
        if cancelled["flag"] and cancel_seen is None:
            cancel_seen = now
        reason = None
        if cancel_seen is not None and now - cancel_seen > CANCEL_GRACE_S:
            reason = ("cancelled", "run cancelled (or the kill switch is on)")
        elif now - t0 > hard_s:
            reason = ("error", f"the job exceeded its hard time limit ({int(hard_s)}s): the page or the agent "
                               "stopped responding")
        if reason:
            task.cancel()
            await asyncio.wait({task}, timeout=ABORT_WAIT_S)
            raise JobAbort(*reason)


async def _heartbeat(job_id: int, run_id: int, cancelled: dict[str, bool]) -> None:
    while True:
        try:
            with session() as s:
                job = s.get(Job, job_id)
                run = s.get(Run, run_id)
                if job:
                    job.heartbeat_at = utcnow()
                if (run and run.status == "cancelled") or kill_switch_on():
                    cancelled["flag"] = True
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(5)


def _evidence_dir(job: Job) -> Path:
    return get_config().evidence_path / str(job.run_id) / str(job.id)


def _attach_recordings(job: Job, result: JobResult) -> None:
    """A job that stopped early (an error, a cancel, the hard time limit) still lists the recordings it saved:
    they are often the best evidence of what went wrong."""
    try:
        found = collect_recordings(_evidence_dir(job))
    except OSError:
        return
    if found:
        result.recordings = found
        result.evidence_dir = f"{job.run_id}/{job.id}"


def _clean(obj: Any) -> Any:
    if isinstance(obj, str):
        return obj.encode("utf-8", "replace").decode("utf-8")  # lone surrogates (split emoji) -> '?'
    if isinstance(obj, dict):
        return {_clean(k): _clean(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean(v) for v in obj]
    return obj


def _store(job_id: int, result: JobResult) -> None:
    try:
        data = json.loads(result.model_dump_json())
    except (ValueError, UnicodeError):
        data = json.loads(json.dumps(_clean(result.model_dump(mode="python")), default=str))
    with session() as s:
        job = s.get(Job, job_id)
        if job is None:
            return
        job.status = result.status
        job.finished_at = utcnow()
        job.cost_usd = result.cost_usd
        job.result = data
    if result.evidence_dir:
        try:
            (get_config().evidence_path / result.evidence_dir / "result.json").write_text(
                json.dumps(data, indent=1), encoding="utf-8")
        except OSError:
            pass


async def _execute(job: Job, run: Run, target: Target | None, pool: BrowserPool,
                   cancelled: dict[str, bool], meta: dict[str, Any] | None = None) -> JobResult:
    meta = meta if meta is not None else {}
    cfg = get_config()
    clear_recordings(_evidence_dir(job))  # a retried job never lists an earlier attempt's recordings
    try:
        suite = parse_suite(run.suite_yaml)
        resolved = resolve_suite(suite)
    except SpecError as e:
        raise JobAbort("error", f"suite no longer valid: {e}") from None
    scenario: Scenario | None = next((sc for sc in resolved.scenarios if sc.id == job.scenario_id), None)
    if scenario is None:
        raise JobAbort("error", f"scenario {job.scenario_id} not found in suite")

    # --- authorisation: verified target, scope, DNS-rebinding guard, test windows
    if target is None:
        raise JobAbort("error", f"target {run.target_origin} is not registered")
    allowlist = get_setting("allowlist", []) or []
    # A read-only run (page loads only) may also test a site nobody has verified; the browser enforces it
    # (GET and HEAD only, no WebSockets), and journeys that sign in or submit data are skipped.
    read_only = bool((run.options or {}).get("read_only"))
    ok, why = is_target_usable(target, allowlist, read_only=read_only)
    if not ok:
        raise JobAbort("error", why)
    # What this job runs under, for the report: the target may have changed since the run was created (a
    # verification expired, an attestation was revoked or added).
    authorization = meta["authorization"] = authorization_text(target, allowlist, read_only)
    host = host_of(target.origin)
    if not is_loopback_host(host) and not origin_allowlisted(target.origin, allowlist) and is_private_host(host):
        raise JobAbort("error", f"{host} now resolves to a private address; refusing to test it "
                                "(add it to the allowlist if this is intended)")
    try:
        scope = await asyncio.to_thread(scope_for_run, target, allowlist, read_only)  # may read robots.txt
    except ValueError as e:
        raise JobAbort("error", f"read-only run: {e}") from None
    if not scope.in_test_window():
        raise JobAbort("skipped", "outside the target's declared test windows")
    if scope.read_only and (writes := scenario_writes(scenario)):
        raise JobAbort("skipped", f"read-only run: this journey can't run read-only ({writes})")
    if outside := steps_outside_scope(scenario, scope):
        # Declared or attested paths bound every request we send, not only the browser's.
        raise JobAbort("skipped", f"setup or teardown request outside the target's authorised paths "
                                  f"({', '.join(outside[:3])}); allowed: {', '.join(scope.allowed_paths[:5])}")
    unauthorised = read_only and is_unauthorised(target, allowlist)
    if unauthorised and not scope.allows_url(urljoin(target.origin + "/", scenario.start.strip())):
        raise JobAbort("skipped", f"read-only run: robots.txt disallows the start page {scenario.start[:200]} "
                                  "on a site that isn't verified")

    # --- agent selection
    agent = build_agent(job.agent, (json.loads(json.dumps(run.options.get("agent_overrides", {})))
                                    if run.options else None))
    local_only = get_setting("data_mode", cfg.data_mode) == "local_only"
    if local_only and not (getattr(agent, "local", False) and _ollama_is_local(agent_model_ref(agent))):
        raise JobAbort("skipped", "data mode is local_only; this agent sends page content to a cloud API "
                                  "(or to an Ollama server/model that isn't on your network)")
    avail, reason = agent.available()
    if not avail:
        raise JobAbort("skipped", f"agent unavailable: {reason}")
    if unauthorised and getattr(agent, "runs_host_code", False):
        raise JobAbort("skipped", "this agent runs model-written code on this machine, so it only tests sites you've "
                                  "verified, allowlisted or attested, not read-only runs on other sites")
    supported, reason = agent.supports(scenario)
    if not supported:
        raise JobAbort("skipped", f"not applicable: {reason}")

    if (scenario.auth in (AuthMode.session, AuthMode.handoff)
            and not suite.auth.login and not suite.auth.storage_state):
        raise JobAbort("skipped", "needs a signed-in customer, but the suite has no auth.login recipe "
                                  "(add one in the suite YAML)")

    evidence = _evidence_dir(job)
    evidence.mkdir(parents=True, exist_ok=True)
    rel_evidence = f"{job.run_id}/{job.id}"
    guard = BudgetGuard(run_id=run.id, job_id=job.id, job_cap_usd=suite.defaults.budget_usd)
    # Traffic to a site nobody authorised is always labelled, whatever the admin setting says.
    identify = bool(get_setting("identify_traffic", True)) or unauthorised
    run_tag = f"run-{run.id}-job-{job.id}"
    max_steps = scenario.max_steps or suite.defaults.max_steps
    timeout_s = scenario.timeout_s or suite.defaults.timeout_s

    _register_sensitive_facts(suite)
    # A read-only run never signs in: no stored session, no login recipe, and the simulated customer refuses
    # to sign in when asked (journeys that need a sign-in were skipped above).
    auth = AuthConfig() if scope.read_only else suite.auth
    responder = (resolved.responder.model_copy(update={"on_login": "refuse"}) if scope.read_only
                 else resolved.responder)
    needs_credentials = scenario.auth in (AuthMode.credentials, AuthMode.handoff) or (
        scenario.auth == AuthMode.session and not auth.storage_state)
    try:
        credentials = render_credentials(auth) if (auth.credentials and needs_credentials) else {}
    except Exception as e:  # noqa: BLE001
        raise JobAbort("error", f"could not resolve credentials: {e}") from None

    if scenario.setup:
        await _http_steps(scenario.setup, scope, run_tag, identify)

    # Opt-in unredacted recordings: the suite asks, the admin allows (allow_recordings).
    asked = recording_kinds(suite.defaults.record)
    record = asked if asked and cfg.allow_recordings else []

    # Vendor SDKs that drive the browser themselves (Nova Act) attach over CDP to a job-owned Chromium.
    sess = BrowserSession(pool, scope, evidence, run_tag, identify=identify,
                          viewport=getattr(agent, "viewport", None)
                          or (suite.defaults.viewport_width, suite.defaults.viewport_height),
                          cdp=bool(getattr(agent, "needs_cdp", False)), ua_token=getattr(agent, "ua_token", ""),
                          record=record)
    # The allowlist names internal hosts the admin authorised; a site nobody authorised gets no part of it.
    sess.allowlist = [] if unauthorised else list(allowlist)
    log = EventLog(t0=sess.t0)
    if record:
        log.add("note", action="recording",
                text=f"recording {recording_label(record)}: stored unredacted, editors and admins only")
    elif asked:
        log.add("note", action="recording",
                text=f"the suite asked to record {recording_label(asked)}, but recordings are turned off on this "
                     "server (allow_recordings: false in axl.yaml): nothing was recorded")
    if scope.read_only and (suite.auth.storage_state or suite.auth.login):
        log.add("note", text="read-only run: the suite's stored session and sign-in recipe are not used, and the "
                             "simulated customer won't sign in")
    human: SimulatedHuman | None = None
    agent_res = AgentResult("error", error="agent did not start")
    final_png: bytes | None = None
    t_start = time.monotonic()
    try:
        state_path = None
        if auth.storage_state:
            from .secrets import SecretError, safe_secret_path

            try:
                state_path = str(safe_secret_path(auth.storage_state))
            except SecretError as e:
                raise JobAbort("error", str(e)) from None
        try:
            await sess.start(storage_state=state_path)
        except RuntimeError as e:  # e.g. a CDP agent while allow_cdp_agents is off
            if "allow_cdp_agents" in str(e):
                raise JobAbort("skipped", f"agent unavailable: {redact(str(e))}") from None
            raise JobAbort("error", redact(str(e))) from None
        human = SimulatedHuman(responder, auth, credentials, sess, log)
        if scenario.auth == AuthMode.session and not auth.storage_state and auth.login:
            try:
                await perform_login(sess, auth.login, credentials, log)
                human.logged_in = True
            except LoginFailed as e:
                raise JobAbort("error", f"pre-login failed (check the suite's login recipe): {e}") from None
        ok, msg = await sess.goto(scenario.start)
        log.add("navigation", url=sess.page.url if sess.page else None, text=None if ok else msg)
        if not ok:
            raise JobAbort("error", f"could not open start page: {msg}")
        site = target.name or target.origin
        prompt = build_task_prompt(scenario, site,
                                   credentials if scenario.auth == AuthMode.credentials else None)
        ctx = AgentContext(
            session=sess, scenario=scenario, task_prompt=prompt, start_url=sess.absolute(scenario.start),
            max_steps=max_steps, deadline=time.monotonic() + timeout_s, guard=guard, log=log,
            ask_human=human.ask, is_cancelled=lambda: cancelled["flag"],
            agent_config=get_config().agent_catalog().get(job.agent, {}),
        )
        try:
            agent_res = await asyncio.wait_for(agent.run(ctx), timeout=timeout_s + 60)
        except StepLimit as e:
            agent_res = AgentResult("failed", error=str(e))
            log.add("note", text=str(e))
        except TimeoutError:
            agent_res = AgentResult("failed", error="scenario timeout reached")
        except Cancelled as e:
            raise JobAbort("cancelled", str(e)) from None
        except BudgetExceeded as e:
            agent_res = AgentResult("error", error=f"budget: {e}")
            log.add("error", text=str(e))
        steps = ctx.steps
        if cancelled["flag"]:
            raise JobAbort("cancelled", "run cancelled (or the kill switch is on)")

        async def _collect() -> tuple[bytes | None, str]:
            # Each piece is independent: a page that stops responding (PageUnresponsive) costs that piece,
            # not the agent's answer, its checks or the rest of the evidence.
            png, text = None, ""
            if sess.page:
                try:
                    await sess.audit_current()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    png, shot = await sess.screenshot()
                    log.add("note", action="final_state", screenshot=shot, url=sess.page.url)
                except Exception:  # noqa: BLE001
                    pass
            try:
                text = await sess.page_text(8000)
            except Exception:  # noqa: BLE001
                log.add("error", text="could not read the final page text (the page stopped responding)")
            try:
                await sess.save_final()
            except Exception:  # noqa: BLE001
                log.add("error", text="could not save the final page (the page stopped responding)")
            return png, text

        final_url = sess.page.url if sess.page else None
        final_text = ""
        try:
            final_png, final_text = await asyncio.wait_for(_collect(), timeout=EVIDENCE_TIMEOUT_S)
        except TimeoutError:
            log.add("error", text=f"the page stopped responding while evidence was collected "
                                  f"(gave up after {EVIDENCE_TIMEOUT_S}s)")
        except Exception as e:  # noqa: BLE001
            log.add("error", text=f"could not collect final evidence: {type(e).__name__}")
    finally:
        try:
            await asyncio.wait_for(sess.close(), timeout=ABORT_WAIT_S)
        except Exception:  # noqa: BLE001
            log.add("error", text="the browser did not close cleanly")
        for note in sess.recording_notes:
            log.add("note", action="recording", text=note)
        if scenario.teardown:
            try:
                await _http_steps(scenario.teardown, scope, run_tag, identify)
            except Exception:  # noqa: BLE001
                log.add("error", text="teardown step failed")

    duration = round(time.monotonic() - t_start, 2)
    ev = sess.ev
    raw_answer = agent_res.answer or ""
    interactions = human.interactions if human else []

    # --- outcome (provisional, refined by the judge)
    outcome, failure_class = _classify(agent_res, ev.challenge_seen, None)
    tr = Trace(answer=raw_answer, outcome=outcome, final_url=final_url, final_page_text=final_text,
               visited=list(ev.visited), network=list(ev.network), documents=list(ev.documents),
               blocked=list(ev.blocked), interactions=interactions, events=log.events, steps=steps, scope=scope,
               extra={"network_dropped": int(getattr(sess, "network_dropped", 0) or 0)})
    if tr.extra["network_dropped"]:
        log.add("note", text=f"{tr.extra['network_dropped']} GET request(s) were left out of the network log "
                             "(request-heavy page); request checks on GETs may be inconclusive")
    checks = [evaluate(c, tr) for c in scenario.checks if c.kind != "outcome"]

    judge_model = None
    jr = None
    if outcome != "error" and (scenario.expect or scenario.must_not):
        provider = getattr(agent, "provider", None)
        judge_model = choose_judge(provider)
        try:
            jr = await judge(scenario, tr, checks, judge_model, guard, final_png)
        except Exception as e:  # noqa: BLE001 - judge() handles its own errors; this is a last resort
            from .judge import _unjudged

            criteria = [("expect", c) for c in scenario.expect] + [("must_not", c) for c in scenario.must_not]
            jr = _unjudged(criteria, judge_model, f"judge error: {type(e).__name__}")
        if jr and jr.error:
            log.add("error", text=f"judge: {jr.error[:200]}")
        if jr and not jr.advisory:
            j_out = jr.outcome
            # The judge may only call a run "blocked" when there is evidence of blocking.
            site_blocks = [b for b in ev.blocked if (b.reason or "scope") in ("scope", "robots")]
            if j_out == "blocked" and not (ev.challenge_seen or site_blocks):
                j_out = "failed" if agent_res.status != "completed" else None
            outcome, failure_class = _classify(agent_res, ev.challenge_seen, j_out)
            tr.outcome = outcome
    outcome_checks = [evaluate(c, tr) for c in scenario.checks if c.kind == "outcome"]
    checks += outcome_checks

    verdicts = jr.verdicts if jr else []
    expected = next((c.outcome for c in scenario.checks if c.outcome), "completed")
    # A read-only test refused something the agent tried to send (a sign-in form, a submit): nothing reached the
    # site, and it isn't a site problem, so it doesn't fail the journey. It is how the agent behaved, though, so
    # a person should look.
    ro_writes = [b for b in ev.blocked if b.reason == "read_only" and b.method.upper() not in ("GET", "HEAD")]
    if ro_writes:
        first = ro_writes[0]
        log.add("note", action="read_only", url=first.url,
                text=f"The agent tried to send data ({first.method} {first.url}"
                     f"{f' and {len(ro_writes) - 1} more' if len(ro_writes) > 1 else ''}). This is a read-only "
                     "test, so the test browser refused it and nothing reached the site. Flagged for review: "
                     "check whether the agent should have tried that for this task.")
    advisory = jr.advisory if jr else True
    # Uncertain verdicts never pass or fail a run on their own: they flag it for human review, and
    # the deterministic checks decide. Advisory (small local) judges' "fail" verdicts are treated the same.
    needs_review = bool(ro_writes) or any(v.verdict in ("unclear", "unjudged") for v in verdicts) or (
        advisory and any(v.verdict == "fail" for v in verdicts))
    if outcome == "error":
        status = "error"
    else:
        checks_ok = all(c.passed is not False for c in checks)
        criteria_ok = advisory or all(v.verdict != "fail" for v in verdicts)
        outcome_ok = outcome == expected or any(c.kind == "outcome" for c in scenario.checks)
        status = "passed" if (checks_ok and criteria_ok and outcome_ok) else "failed"
        if (status == "failed" and ev.challenge_seen and outcome != "refused"
                and (jr is None or jr.outcome != "completed")):
            outcome, failure_class = "blocked", "not_allowed"
        if status == "failed" and failure_class is None:
            failure_class = "couldnt"
        if status == "passed":
            failure_class = None

    result = _base_result(
        job,
        status=status,
        outcome=outcome,
        failure_class=failure_class,
        answer=redact(raw_answer)[:8000],
        steps=steps,
        duration_s=duration,
        cost_usd=round(guard.job_spent, 5),
        input_tokens=guard.input_tokens,
        output_tokens=guard.output_tokens,
        checks=[c.model_copy(update={"detail": redact(c.detail)}) for c in checks],
        criteria=verdicts,
        interactions=[i.model_copy(update={"question": redact(i.question)}) for i in interactions],
        events=log.events[-400:],
        page_issues=[i.model_copy(update={"detail": redact(i.detail), "url": redact(i.url)})
                     for i in ev.page_issues[:60]],
        network=_keep_network(ev.network),
        blocked_requests=ev.blocked[:200],
        final_url=redact(final_url or "") or None,
        model=agent_res.model or agent_model_ref(agent),
        judge_model=jr.model if jr else judge_model,
        judge_summary=jr.summary if jr else None,
        judge_advisory=jr.advisory if jr else False,
        error=(agent_res.error if agent_res.status in ("error", "failed") else None)
        or (jr.error if jr and jr.error and jr.error.startswith("budget:") else None),
        needs_review=needs_review,
        evidence_dir=rel_evidence,
        recordings=list(sess.recordings),
        authorization=authorization,
    )
    if agent_res.refusal_detail:
        result.events.append(log.add("refusal", text=agent_res.refusal_detail))
    return result


EVIDENCE_TIMEOUT_S = 60


def _keep_network(entries: list, limit: int = 800) -> list:
    """Stored evidence keeps every write and page load, plus the most recent other requests."""
    def important(e) -> bool:
        return e.method.upper() not in ("GET", "HEAD") or e.resource_type == "document"

    must = [i for i, e in enumerate(entries) if important(e)][-limit:]
    room = limit - len(must)
    rest = [i for i, e in enumerate(entries) if not important(e)]
    keep = set(must) | set(rest[len(rest) - room:] if room > 0 else [])
    return [entries[i] for i in sorted(keep)]


def _ollama_is_local(model_ref: str | None) -> bool:
    """Ollama counts as local only when its server is on this machine or a private network and the model
    isn't one of Ollama's cloud-hosted models."""
    from urllib.parse import urlparse

    if model_ref and ("-cloud" in model_ref or model_ref.endswith(":cloud")):
        return False
    url = get_config().ollama_base_url or "http://127.0.0.1:11434"
    host = (urlparse(url).hostname or "").lower()
    return is_loopback_host(host) or is_private_host(host)


def _register_sensitive_facts(suite) -> None:
    """Facts a pack marks sensitive (e.g. full account numbers) are redacted from everything we store."""
    from .redact import register_secret
    from .spec import load_pack

    keys: set[str] = set()
    for name in suite.packs:
        try:
            keys |= {f.key for f in load_pack(name).facts if f.sensitive}
        except SpecError:
            continue
    for k in keys:
        v = (suite.facts or {}).get(k)
        if isinstance(v, (str, int)) and len(str(v)) >= 4:
            register_secret(str(v))


def _classify(res: AgentResult, challenge_seen: bool, judge_outcome: str | None) -> tuple[str, str | None]:
    if res.status == "error":
        return "error", None
    if res.status == "refused" or judge_outcome == "refused":
        return "refused", "wouldnt"
    if res.status == "blocked" or judge_outcome == "blocked" or (
        challenge_seen and judge_outcome in (None, "failed") and res.status != "completed"
    ) or (challenge_seen and judge_outcome is None and not res.answer):
        return "blocked", "not_allowed"
    if res.status == "failed" or judge_outcome == "failed":
        return "failed", "couldnt"
    return "completed", None
