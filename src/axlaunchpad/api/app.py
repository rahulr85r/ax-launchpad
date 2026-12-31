# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Control plane: REST API + web UI + embedded workers and scheduler."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select

from .. import __version__
from ..agents import catalog_view
from ..alerts import WebhookError, validate_webhook
from ..budget import budget_info
from ..config import get_config
from ..db import (
    ROLES,
    ApiToken,
    AuditLog,
    Job,
    Run,
    Schedule,
    SuiteRow,
    Target,
    all_settings,
    audit,
    create_token,
    get_engine,
    get_setting,
    iso,
    lookup_token,
    session,
    set_setting,
    utcnow,
)
from ..models import JobResult, RunSummary
from ..orchestrator import RunRefused, cancel_run, create_run_for_suite_row, jobs_for_run, plan, run_progress
from ..reports import (
    RECORDING_INFO,
    RECORDING_LINK_TTL_S,
    check_evidence_sig,
    recording_sig_scope,
    render_html,
    render_junit,
    render_markdown,
    sign_evidence,
    without_recordings,
)
from ..scheduler import next_time, valid_cron
from ..spec import SpecError, Suite, list_packs, load_pack, parse_suite, resolve_suite, suite_to_yaml
from ..verification import (
    attest_target,
    authorization_text,
    host_of,
    instructions,
    is_loopback_host,
    is_private_host,
    new_token,
    origin_of,
    revoke_attestation,
    scenario_writes,
    verify_target_row,
)

WEB_DIST = Path(__file__).resolve().parent.parent / "web_dist"
MAX_BODY = 1_000_000
RANK = {r: i for i, r in enumerate(ROLES)}

_stop = asyncio.Event()


@contextlib.asynccontextmanager
async def _lifespan(_app: FastAPI):
    """Embedded workers + scheduler run inside the server process (set embedded_workers: 0 to scale out)."""
    from ..scheduler import scheduler_loop
    from ..worker import worker_loop

    get_engine()
    cfg = get_config()
    _stop.clear()
    tasks = []
    if cfg.server.embedded_workers > 0:
        tasks.append(asyncio.create_task(worker_loop(cfg.server.embedded_workers, _stop)))
    tasks.append(asyncio.create_task(scheduler_loop(_stop)))
    try:
        yield
    finally:
        _stop.set()
        for t in tasks:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(t, timeout=20)


app = FastAPI(title="AX Launchpad", version=__version__, docs_url="/api/docs", openapi_url="/api/openapi.json",
              redoc_url=None, lifespan=_lifespan)


# ---------------------------------------------------------------- middleware


# The first admin has no token yet. The app's own X-AXL-Client header is required instead: a page on another
# site can't send a custom header here without a CORS preflight, which this server never grants.
TOKENLESS_POSTS = {"/api/setup/claim"}


class BodyGuard:
    """Pure ASGI guard, outermost: requests with a body must carry a bearer token (checked cheaply
    for presence before anything is read), and bodies are capped by bytes actually received,
    so chunked uploads can't exhaust memory."""

    def __init__(self, app) -> None:
        self.inner = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] in ("GET", "HEAD", "OPTIONS"):
            return await self.inner(scope, receive, send)
        headers = dict(scope.get("headers") or [])
        first_run = scope.get("path") in TOKENLESS_POSTS and bool(headers.get(b"x-axl-client"))
        if not first_run and not headers.get(b"authorization", b"").lower().startswith(b"bearer "):
            return await JSONResponse({"detail": "missing or invalid token"}, status_code=401)(scope, receive, send)
        cl = headers.get(b"content-length", b"")
        if cl.isdigit() and int(cl) > MAX_BODY:
            return await JSONResponse({"detail": "request body too large"}, status_code=413)(scope, receive, send)
        seen = 0

        async def limited():
            nonlocal seen
            msg = await receive()
            if msg["type"] == "http.request":
                seen += len(msg.get("body", b""))
                if seen > MAX_BODY:
                    raise HTTPException(413, "request body too large")
            return msg

        try:
            return await self.inner(scope, limited, send)
        except _TooLarge:  # pragma: no cover - FastAPI normally turns the HTTPException into a 413
            return await JSONResponse({"detail": "request body too large"}, status_code=413)(scope, receive, send)


class _TooLarge(Exception):
    pass


# allow-downloads: editors' reports link recordings (served as attachments); the report runs no script.
REPORT_CSP = ("sandbox allow-popups allow-popups-to-escape-sandbox allow-downloads; default-src 'none'; "
              "img-src 'self' data:; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; "
              "form-action 'none'")
APP_CSP = ("default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
           "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


class SecurityHeaders:
    """Pure ASGI (no BaseHTTPMiddleware task groups): adds security headers to every response."""

    def __init__(self, app) -> None:
        self.inner = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.inner(scope, receive, send)
        path = scope.get("path", "")
        csp = REPORT_CSP if path.endswith("/report") else None if path.startswith("/api/docs") else APP_CSP

        async def send_with_headers(msg):
            if msg["type"] == "http.response.start":
                headers = [(k, v) for k, v in msg.get("headers", []) if k.lower() != b"content-security-policy"]
                headers += [(b"x-content-type-options", b"nosniff"), (b"referrer-policy", b"no-referrer"),
                            (b"x-frame-options", b"DENY")]
                if csp:
                    headers.append((b"content-security-policy", csp.encode()))
                msg = {**msg, "headers": headers}
            await send(msg)

        await self.inner(scope, receive, send_with_headers)


# ---------------------------------------------------------------- auth


class Principal(BaseModel):
    name: str
    role: str


def principal(request: Request) -> Principal:
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    row = lookup_token(token) if token else None
    if row is None:
        raise HTTPException(401, "missing or invalid token")
    return Principal(name=row.name, role=row.role)


def require(role: str):
    def dep(p: Principal = Depends(principal)) -> Principal:
        if RANK[p.role] < RANK[role]:
            raise HTTPException(403, f"this action needs the {role} role (you are {p.role})")
        return p

    return dep


viewer, runner, editor, admin = (require(r) for r in ROLES)


def _refused(e: RunRefused) -> HTTPException:
    return HTTPException(e.code, str(e))


# ---------------------------------------------------------------- masking for viewers

MASK = "********"


def _can_see_sensitive(p: Principal) -> bool:
    """Editors and admins see sensitive fact values; viewers and runners get them masked (as on /suites)."""
    return RANK[p.role] >= RANK["editor"]


def _sensitive_values(suite_yaml: str | None) -> list[str]:
    """Values of the facts a suite's packs mark sensitive (e.g. full account numbers)."""
    from ..spec import load_pack, safe_yaml

    if not suite_yaml:
        return []
    try:
        data = safe_yaml(suite_yaml)
    except Exception:  # noqa: BLE001 - unparseable snapshot: nothing we can identify
        return []
    if not isinstance(data, dict) or not isinstance(data.get("facts"), dict):
        return []
    keys: set[str] = set()
    for name in data.get("packs") or []:
        try:
            keys |= {f.key for f in load_pack(str(name)).facts if f.sensitive}
        except Exception:  # noqa: BLE001 - unknown pack: no sensitive facts from it
            continue
    vals = {str(v) for k, v in data["facts"].items()
            if k in keys and isinstance(v, (str, int)) and not isinstance(v, bool) and len(str(v)) >= 4}
    return sorted(vals, key=len, reverse=True)


def _masker(values: list[str]) -> Callable[[str], str] | None:
    """A function that replaces each value, and the ways it shows up in HTML, URLs, JSON or re-formatted
    digit groups ('000123454821' as '0001 2345-4821'), with ********."""
    if not values:
        return None
    from html import escape
    from urllib.parse import quote, quote_plus

    literals: set[str] = set()
    patterns: list[re.Pattern[str]] = []
    for v in values:
        literals |= {v, escape(v), quote(v, safe=""), quote_plus(v), json.dumps(v)[1:-1]}
        digits = re.sub(r"[\s\-.•]", "", v)
        if digits.isdigit() and len(digits) >= 6:
            patterns.append(re.compile(r"(?<!\d)" + r"[\s\-.•]{0,3}".join(digits) + r"(?!\d)"))
    ordered = sorted((x for x in literals if len(x) >= 4), key=len, reverse=True)

    def mask(text: str) -> str:
        for x in ordered:
            if x in text:
                text = text.replace(x, MASK)
        for pat in patterns:
            text = pat.sub(MASK, text)
        return text

    return mask


def _mask_tree(obj: Any, mask: Callable[[str], str] | None) -> Any:
    if mask is None:
        return obj
    if isinstance(obj, str):
        return mask(obj)
    if isinstance(obj, list):
        return [_mask_tree(x, mask) for x in obj]
    if isinstance(obj, dict):
        return {k: _mask_tree(v, mask) for k, v in obj.items()}
    return obj


def _mask_for(p: Principal | None, suite_yaml: str | None) -> Callable[[str], str] | None:
    """The masker to apply for this caller (None = show everything). p=None means 'mask'."""
    if p is not None and _can_see_sensitive(p):
        return None
    return _masker(_sensitive_values(suite_yaml))


# ---------------------------------------------------------------- serialisers


def _needs_allowlist(t: Target) -> bool:
    """Loopback and private-network hosts can't be verified by DNS or a well-known file in server mode:
    only an admin allowlist entry makes them testable."""
    if t.verification_status in ("verified", "exempt", "allowlisted", "attested"):
        return False
    return is_loopback_host(host_of(t.origin)) or "private network" in (t.verification_message or "")


def target_out(t: Target) -> dict[str, Any]:
    return {
        "id": t.id, "name": t.name, "base_url": t.base_url, "origin": t.origin,
        "verification": {
            "status": t.verification_status, "method": t.verification_method, "token": t.token,
            "verified_at": iso(t.verified_at), "expires_at": iso(t.expires_at), "message": t.verification_message,
            "instructions": instructions(t.origin, t.token), "needs_allowlist": _needs_allowlist(t),
            # How a run would be authorised now, and the attestation (who, why, when, expiry) if any.
            "authorization": authorization_text(t, get_setting("allowlist", []) or [], False),
            "attestation": (t.scope or {}).get("attestation") if t.verification_status == "attested" else None,
            "strict": get_config().require_ownership_proof,
        },
        "scope": t.scope or {"allowed_paths": ["/"], "max_concurrency": 2, "test_windows": []},
        "created_at": iso(t.created_at),
    }


@functools.lru_cache(maxsize=512)
def _gate_configured(suite_yaml: str | None) -> bool:
    """Whether the suite sets any score threshold (fail_under, min_pass_rate, max_regression). Without
    one, the gate only checks that the run could measure, so 'passed' says nothing about the score."""
    from ..spec import safe_yaml

    try:
        gate = (safe_yaml(suite_yaml or "") or {}).get("gate") or {}
    except Exception:  # noqa: BLE001
        return True
    return isinstance(gate, dict) and any(gate.get(k) is not None for k in ("fail_under", "min_pass_rate", "max_regression"))


def run_out(r: Run) -> dict[str, Any]:
    prog = run_progress(r.id)
    sm = r.summary or {}
    gate = sm.get("gate") or {}
    return {
        "id": r.id, "suite": r.suite_name, "suite_id": r.suite_id, "status": r.status, "trigger": r.trigger,
        "created_by": r.created_by, "created_at": iso(r.created_at), "finished_at": iso(r.finished_at),
        "readiness": r.readiness, "progress": {"done": prog["done"], "total": prog["total"]},
        "cost_usd": round(r.cost_usd or 0, 4), "gate_passed": r.gate_passed, "target": r.target_origin,
        # 'could not measure' (errors, nothing ran, cancelled) vs 'agents did badly': CI exit 2 vs 1.
        "gate_error": bool(gate.get("error")) if isinstance(gate, dict) else False,
        "gate_configured": _gate_configured(r.suite_yaml),
        "baseline_only": bool(sm.get("baseline_only")),
        "has_summary": r.summary is not None,
    }


#: Job states with no outcome yet (or ever): the API reports the state instead of inventing an outcome.
NO_OUTCOME_STATES = ("queued", "claimed", "running", "skipped", "cancelled")


def job_out(j: Job) -> dict[str, Any]:
    res = j.result or {}
    return {
        "id": j.id, "scenario_id": j.scenario_id, "agent": j.agent, "repetition": j.repetition,
        "status": j.status, "outcome": None if j.status in NO_OUTCOME_STATES else res.get("outcome"),
        "failure_class": res.get("failure_class"),
        "steps": res.get("steps", 0), "duration_s": res.get("duration_s", 0.0), "cost_usd": j.cost_usd or 0.0,
        "needs_review": res.get("needs_review", False), "error": res.get("error"),
    }


def _suite_meta(row: SuiteRow) -> dict[str, Any]:
    try:
        suite = parse_suite(row.yaml)
        resolved = resolve_suite(suite)
        packs, agents, n = suite.packs, suite.agents, len(resolved.scenarios)
        target = suite.target.base_url
    except SpecError:
        packs, agents, n, target = [], [], 0, None
    with session() as s:
        last = s.scalar(select(Run).where(Run.suite_id == row.id).order_by(Run.id.desc()).limit(1))
        last_out = run_out(last) if last else None
    return {"id": row.id, "name": row.name, "target_id": row.target_id, "target": target, "packs": packs,
            "agents": agents, "scenario_count": n, "updated_at": iso(row.updated_at), "last_run": last_out}


# ---------------------------------------------------------------- health / me / dashboard


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"status": "ok", "version": __version__}


@app.get("/api/me")
def me(p: Principal = Depends(viewer)) -> dict[str, Any]:
    return p.model_dump()


FINISHED_MEASURABLE = ("completed", "budget_exceeded")  # cancelled runs are partial: never a suite's score
DASHBOARD_WINDOW = 200  # most recent finished runs the dashboard looks at


def _journey_score(d: dict) -> float | None:
    """Agent Journey Score of a summary or agent score (journey_score; readiness is the older name)."""
    return d.get("journey_score") if "journey_score" in d else d.get("readiness")


def _mean(vals: list[float], nd: int = 1) -> float | None:
    return round(sum(vals) / len(vals), nd) if vals else None


@app.get("/api/dashboard")
def dashboard(p: Principal = Depends(viewer)) -> dict[str, Any]:
    """Headline Journey Score = mean over suites (suite + target) of each suite's latest finished run
    that could measure (gate error false) and scored at least one AI agent. Cancelled runs, runs that
    could not measure and baseline-only runs (scripted, not AI) are never averaged in; the response
    says which suites were counted and which latest runs were left out, so the UI can explain it."""
    with session() as s:
        runs = s.scalars(select(Run).order_by(Run.id.desc()).limit(12)).all()
        finished = s.scalars(select(Run).where(Run.summary.is_not(None), Run.status.in_(FINISHED_MEASURABLE))
                             .order_by(Run.id.desc()).limit(DASHBOARD_WINDOW)).all()
        counts = {
            "targets": s.scalar(select(func.count()).select_from(Target)),
            "suites": s.scalar(select(func.count()).select_from(SuiteRow)),
            "schedules": s.scalar(select(func.count()).select_from(Schedule)),
            "runs_today": s.scalar(select(func.count()).select_from(Run).where(
                Run.created_at >= utcnow().replace(hour=0, minute=0, second=0, microsecond=0))),
        }
        latest_runs = [run_out(r) for r in runs]
        rows = [(r.id, r.suite_name, r.target_origin, iso(r.created_at), r.summary, r.suite_yaml)
                for r in reversed(finished)]  # oldest first
    from ..agents import is_baseline

    scored: dict[tuple[str, str], dict[str, Any]] = {}  # suite key -> latest counted run
    left_out: dict[tuple[str, str], dict[str, Any]] = {}  # suite key -> newer run that was not counted
    measured: dict[tuple[str, str], tuple[int, dict, str]] = {}  # suite key -> latest run that could measure
    per_agent: dict[tuple[str, tuple[str, str]], dict[str, Any]] = {}  # (agent, suite key) -> latest score
    agent_runs: dict[str, int] = {}
    baselines: set[str] = set()
    trend: list[dict[str, Any]] = []
    for rid, suite, target, at, sm, suite_yaml in rows:
        key = (suite, target)
        gate = sm.get("gate") or {}
        could_not_measure = isinstance(gate, dict) and bool(gate.get("error"))
        baseline_only = bool(sm.get("baseline_only"))
        score = _journey_score(sm)
        run_base = set(sm.get("baselines") or [])
        # A baseline-only run reports 'could not measure' (no AI agent ran), but its baseline was measured:
        # keep the baseline's row and the site issues it found, never its score in the headline.
        if not could_not_measure or baseline_only:
            measured[key] = (rid, sm, suite_yaml)
            for a, sc in (sm.get("agent_scores") or {}).items():
                a_score = _journey_score(sc) if isinstance(sc, dict) else None
                if a_score is None:
                    continue
                is_base = a in run_base or is_baseline(a)
                if could_not_measure and not is_base:
                    continue
                per_agent[(a, key)] = {"readiness": a_score, "pass_rate": sc.get("pass_rate"), "run_id": rid}
                agent_runs[a] = agent_runs.get(a, 0) + 1
                if is_base:
                    baselines.add(a)
        if baseline_only:
            left_out[key] = {"suite": suite, "target": target, "run_id": rid, "reason": "baseline_only"}
            continue
        if could_not_measure:
            left_out[key] = {"suite": suite, "target": target, "run_id": rid, "reason": "could_not_measure"}
            continue
        if score is None:
            left_out[key] = {"suite": suite, "target": target, "run_id": rid, "reason": "no_score"}
            continue
        left_out.pop(key, None)
        scored[key] = {"suite": suite, "target": target, "run_id": rid, "readiness": score}
        trend.append({"run_id": rid, "at": at, "suite": suite, "run_readiness": score,
                      "readiness": _mean([v["readiness"] for v in scored.values()])})
    agent_rows = []
    for a in sorted({a for a, _ in per_agent}):
        mine = [v for (ag, _), v in per_agent.items() if ag == a]
        agent_rows.append({
            "agent": a, "baseline": a in baselines,
            "readiness": _mean([v["readiness"] for v in mine]),
            "pass_rate": _mean([v["pass_rate"] for v in mine if v["pass_rate"] is not None], 3),
            "suites": len(mine), "runs": agent_runs.get(a, 0),
        })
    # AI agents ranked by score; baselines listed after them, never ranked among them.
    agent_rows.sort(key=lambda r: (r["baseline"], -(r["readiness"] if r["readiness"] is not None else -1)))
    issues: list[dict] = []
    for _key, (_rid, sm, suite_yaml) in sorted(measured.items(), key=lambda kv: -kv[1][0]):
        mask = _mask_for(p, suite_yaml)
        issues += [_mask_tree(i, mask) for i in (sm.get("top_issues") or [])[:5]]
    basis = sorted(scored.values(), key=lambda v: (v["suite"], v["target"]))
    return {
        "readiness": _mean([v["readiness"] for v in basis]),
        "readiness_basis": basis,
        "readiness_excluded": sorted(left_out.values(), key=lambda v: (v["suite"], v["target"])),
        "readiness_trend": trend[-30:], "latest_runs": latest_runs, "agents": agent_rows,
        "top_issues": issues[:8], "budget": budget_info(), "kill_switch": bool(get_setting("kill_switch", False)),
        "counts": counts,
    }


# ---------------------------------------------------------------- agents / packs


@app.get("/api/agents")
def agents(p: Principal = Depends(viewer)) -> list[dict[str, Any]]:
    from ..agents import is_baseline

    # baseline = scripted reference journeys (not AI): the UI labels them and never ranks them as agents.
    return [{**a, "baseline": is_baseline(a["name"])} for a in catalog_view()]


@app.get("/api/packs")
def packs(p: Principal = Depends(viewer)) -> list[dict[str, Any]]:
    return [{"pack": pk.pack, "title": pk.title, "description": pk.description, "scenario_count": len(pk.scenarios),
             "facts": [f.model_dump() for f in pk.facts]} for pk in list_packs()]


@app.get("/api/packs/{name}")
def pack(name: str, p: Principal = Depends(viewer)) -> dict[str, Any]:
    try:
        pk = load_pack(name)
    except SpecError as e:
        raise HTTPException(404, str(e)) from None
    out = json.loads(pk.model_dump_json(by_alias=True))
    # Whether each journey only reads pages, or signs in / submits data (read-only runs skip those).
    for sc_out, sc in zip(out.get("scenarios", []), pk.scenarios, strict=False):
        sc_out["writes"] = scenario_writes(sc)
    return out


# ---------------------------------------------------------------- targets


class TargetIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    base_url: str = Field(min_length=8, max_length=500)


@app.get("/api/targets")
def list_targets(p: Principal = Depends(viewer)) -> list[dict[str, Any]]:
    with session() as s:
        return [target_out(t) for t in s.scalars(select(Target).order_by(Target.id))]


@app.post("/api/targets")
def add_target(body: TargetIn, p: Principal = Depends(editor)) -> dict[str, Any]:
    try:
        origin = origin_of(body.base_url.strip())
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    with session() as s:
        if s.scalar(select(Target).where(Target.origin == origin)):
            raise HTTPException(409, f"target {origin} already exists")
        t = Target(name=body.name.strip(), base_url=origin, origin=origin, token=new_token(), created_by=p.name)
        s.add(t)
        verify_target_row(t, get_setting("allowlist", []) or [])
        s.flush()
        out = target_out(t)
    audit(p.name, "target.create", "target", out["id"], origin=origin, status=out["verification"]["status"])
    return out


@app.get("/api/targets/{tid}")
def get_target(tid: int, p: Principal = Depends(viewer)) -> dict[str, Any]:
    with session() as s:
        t = s.get(Target, tid)
        if not t:
            raise HTTPException(404, "target not found")
        return target_out(t)


@app.post("/api/targets/{tid}/verify")
def verify_target(tid: int, p: Principal = Depends(editor)) -> dict[str, Any]:
    with session() as s:
        t = s.get(Target, tid)
        if not t:
            raise HTTPException(404, "target not found")
        verify_target_row(t, get_setting("allowlist", []) or [])
        out = target_out(t)
    audit(p.name, "target.verify", "target", tid, status=out["verification"]["status"])
    return out


class AttestIn(BaseModel):
    reason: str = Field(min_length=8, max_length=300)
    days: int = Field(default=30, ge=1, le=90)
    paths: list[str] = Field(default_factory=list, max_length=50)


@app.post("/api/targets/{tid}/attest")
def attest(tid: int, body: AttestIn, p: Principal = Depends(admin)) -> dict[str, Any]:
    """An admin authorises testing a public site that can't publish proof (audited, expires, on every report)."""
    with session() as s:
        t = s.get(Target, tid)
        if not t:
            raise HTTPException(404, "target not found")
        origin = t.origin
    try:
        attest_target(origin, p.name, body.reason, days=body.days, paths=body.paths or None)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    with session() as s:
        return target_out(s.get(Target, tid))


@app.delete("/api/targets/{tid}/attest")
def withdraw_attestation(tid: int, p: Principal = Depends(admin)) -> dict[str, Any]:
    with session() as s:
        t = s.get(Target, tid)
        if not t:
            raise HTTPException(404, "target not found")
        origin = t.origin
    if not revoke_attestation(origin, p.name):
        raise HTTPException(409, "this target has no attestation")
    with session() as s:
        return target_out(s.get(Target, tid))


@app.delete("/api/targets/{tid}")
def delete_target(tid: int, p: Principal = Depends(editor)) -> dict[str, Any]:
    with session() as s:
        t = s.get(Target, tid)
        if not t:
            raise HTTPException(404, "target not found")
        if s.scalar(select(func.count()).select_from(SuiteRow).where(SuiteRow.target_id == tid)):
            raise HTTPException(409, "target is used by suites; delete or retarget them first")
        s.delete(t)
    audit(p.name, "target.delete", "target", tid)
    return {"deleted": True}


# ---------------------------------------------------------------- demo sites


@app.get("/api/demo")
def demo_sites(p: Principal = Depends(viewer)) -> dict[str, Any]:
    """The bundled demo sites this server is running (`axl serve --with-demo`), each with a ready suite."""
    from ..demo.server import SITES
    from ..demo.suites import demo_suite
    from ..settings import DEMO_SITES_KEY

    running = get_setting(DEMO_SITES_KEY, {}) or {}
    return {"sites": [{"site": k, "name": SITES[k]["name"], "pack": SITES[k]["pack"], "url": url,
                       "suite": demo_suite(k, url)} for k, url in running.items() if k in SITES]}


# ---------------------------------------------------------------- preflight


class PreflightIn(BaseModel):
    url: str = Field(min_length=8, max_length=2000)


_PREFLIGHT_BUSY: set[str] = set()


@app.post("/api/preflight")
async def preflight_api(body: PreflightIn, p: Principal = Depends(runner)) -> dict[str, Any]:
    """The same no-AI checks as `axl preflight`, under the same rules (preflight.authorise): an unverified
    public site is allowed (page loads only, labelled, robots.txt respected for every URL fetched) unless
    strict mode is on; an authorised one keeps its authorised paths and test windows; internal hosts need
    the allowlist. Never creates a target. One preflight at a time per user."""
    from .. import verification
    from ..db import kill_switch_on
    from ..preflight import KIND_LABEL, authorise, run_preflight

    if kill_switch_on():
        raise HTTPException(409, "the kill switch is on")
    url = body.url.strip()
    try:
        origin = origin_of(url)
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    allowlist = get_setting("allowlist", []) or []
    with session() as s:
        t = s.scalar(select(Target).where(Target.origin == origin))
        if t is not None:
            s.expunge(t)
    host = host_of(origin)
    internal = is_loopback_host(host) or await asyncio.to_thread(is_private_host, host)
    if t is None:  # not registered: judged without adding it (internal hosts by the local rules, no network)
        t = Target(name=origin, base_url=origin, origin=origin, token="", verification_status="pending")
        if internal:
            res = await asyncio.to_thread(verification.check_target, origin, "", allowlist)
            t.verification_status = res.status
            t.scope = res.scope.to_dict()  # the paths and test windows its well-known file declares
    if p.name in _PREFLIGHT_BUSY:
        raise HTTPException(429, "a preflight of yours is still running")
    _PREFLIGHT_BUSY.add(p.name)
    try:
        permit = await asyncio.to_thread(authorise, t, url, allowlist)  # may read robots.txt
        if not permit.ok:
            why = permit.why
            if permit.refused == "usable" and internal:
                why = (f"{host} is on this machine or a private network: an admin adds it to the allowlist in "
                       "Settings before it can be tested")
            raise HTTPException(403, why)
        rep = await asyncio.to_thread(run_preflight, url,
                                      permit.unverified or bool(get_setting("identify_traffic", True)),
                                      scope=permit.scope, allow_internal=permit.allow_internal)
    finally:
        _PREFLIGHT_BUSY.discard(p.name)
    unverified = permit.unverified
    audit(p.name, "preflight.run", "target", t.id, origin=origin, unverified=unverified)
    return {"url": rep.url, "origin": origin, "unverified": unverified, "worst": rep.worst,
            "findings": [{"check": f.check, "status": f.status, "title": f.title, "detail": f.detail, "fix": f.fix}
                         for f in rep.findings],
            # robots rules per AI agent, with what each kind of agent is for
            "robots": [{**r, "kind_label": KIND_LABEL.get(str(r.get("kind", "")), r.get("kind"))} for r in rep.robots]}


class InspectIn(BaseModel):
    path: str = Field(default="/", min_length=1, max_length=2000)


_GUIDE_BUSY: set[str] = set()


@contextlib.contextmanager
def _one_at_a_time(who: str):
    if who in _GUIDE_BUSY:
        raise HTTPException(429, "one of your page checks is still running")
    _GUIDE_BUSY.add(who)
    try:
        yield
    finally:
        _GUIDE_BUSY.discard(who)


def _guide_target(tid: int, read_only: bool) -> tuple[Target, list[str], Any]:
    """The target and the scope a guided-setup browser check runs under: the same rules as a run."""
    from ..db import kill_switch_on
    from ..verification import is_target_usable, scope_for_run

    if kill_switch_on():
        raise HTTPException(409, "the kill switch is on")
    with session() as s:
        t = s.get(Target, tid)
        if not t:
            raise HTTPException(404, "target not found")
        s.expunge(t)
    allowlist = get_setting("allowlist", []) or []
    ok, why = is_target_usable(t, allowlist, read_only=read_only)
    if not ok:
        raise HTTPException(403, why)
    try:
        scope = scope_for_run(t, allowlist, read_only)
    except ValueError as e:
        raise HTTPException(403, f"read-only check: {e}") from None
    return t, allowlist, scope


@app.post("/api/targets/{tid}/inspect")
async def inspect_target_page(tid: int, body: InspectIn, p: Principal = Depends(runner)) -> dict[str, Any]:
    """Load one page of the target (a GET) and list its visible form fields and buttons, with a selector for
    each and a screenshot: how the guided setup finds the sign-in fields. No model is called; nothing stored."""
    from ..login_check import inspect_page
    from ..verification import is_unauthorised

    t, allowlist, scope = await asyncio.to_thread(_guide_target, tid, True)
    path = body.path.strip()
    if not path.startswith("/"):
        raise HTTPException(422, "give a path on the target, starting with /")
    identify = bool(get_setting("identify_traffic", True)) or is_unauthorised(t, allowlist)
    with _one_at_a_time(p.name):
        try:
            out = await inspect_page(scope, allowlist, path, identify)
        except TimeoutError:
            raise HTTPException(504, "the page took too long to load") from None
    audit(p.name, "target.inspect", "target", tid, path=path[:200])
    return out


class TestLoginIn(BaseModel):
    yaml: str = Field(min_length=1, max_length=512_000)


@app.post("/api/suites/test-login")
async def test_login(body: TestLoginIn, p: Principal = Depends(editor)) -> dict[str, Any]:
    """Run the suite's sign-in recipe once with its test credentials and return a screenshot of the result.
    It signs in, so the target must be authorised (proof, allowlist or attestation). Editors and admins only:
    the screenshot shows the signed-in test account. Nothing is stored."""
    from ..login_check import try_login
    from ..secrets import SecretError

    try:
        suite = parse_suite(body.yaml)
    except SpecError as e:
        raise HTTPException(422, str(e)) from None
    with session() as s:
        t = s.scalar(select(Target).where(Target.origin == origin_of(suite.target.base_url)))
        tid = t.id if t else None
    if tid is None:
        raise HTTPException(404, "add this site as a target first")
    _, allowlist, scope = await asyncio.to_thread(_guide_target, tid, False)
    with _one_at_a_time(p.name):
        try:
            out = await try_login(suite, scope, allowlist, bool(get_setting("identify_traffic", True)))
        except SecretError as e:
            raise HTTPException(422, f"credentials: {e}") from None
        except TimeoutError:
            raise HTTPException(504, "signing in took too long") from None
    audit(p.name, "suite.test_login", "target", tid, ok=out["ok"])
    return out


# ---------------------------------------------------------------- suites


class SuiteIn(BaseModel):
    yaml: str | None = Field(default=None, max_length=512_000)
    name: str | None = None
    target_id: int | None = None
    packs: list[str] = Field(default_factory=list)
    agents: list[str] = Field(default_factory=list)
    facts: dict[str, Any] = Field(default_factory=dict)
    runs: int | None = Field(default=None, ge=1, le=20)


def _suite_from_body(body: SuiteIn) -> Suite:
    if body.yaml:
        return parse_suite(body.yaml)
    if not body.name or not body.target_id or not body.packs:
        raise SpecError("quick form needs name, target_id and at least one pack (or send yaml)")
    with session() as s:
        t = s.get(Target, body.target_id)
        if not t:
            raise SpecError("target not found")
        base_url, tname = t.origin, t.name
    data: dict[str, Any] = {"suite": body.name, "target": {"base_url": base_url, "name": tname},
                            "packs": body.packs, "agents": body.agents,
                            "facts": {k: v for k, v in body.facts.items() if v not in (None, "")}}
    if body.runs:
        data["defaults"] = {"runs": body.runs}
    return Suite.model_validate(data)


def _estimate(suite: Suite) -> tuple[dict, list[str], list[dict], list[dict]]:
    pl = plan(suite)
    no_login = not suite.auth.login and not suite.auth.storage_state
    scen = []
    for s in pl.resolved.scenarios:
        writes = scenario_writes(s)
        skip = None
        if no_login and s.auth.value in ("session", "handoff"):
            skip = "needs a signed-in customer, and the suite has no sign-in recipe"
        elif suite.target.read_only and writes:
            skip = f"read-only run: {writes}"
        scen.append({"id": s.id, "title": s.title or s.id, "category": s.category.value, "auth": s.auth.value,
                     "task": s.task, "why": s.why, "tags": s.tags, "writes": writes, "skip": skip})
    skipped = [{"id": k, "missing_facts": v} for k, v in pl.resolved.skipped_missing_facts.items()]
    return pl.estimate, pl.warnings, scen, skipped


def _credential_status(suite: Suite) -> dict[str, str]:
    """Whether each sign-in credential reference can be used here, without reading any value:
    set | missing | not_allowed | literal (written in the suite) | unchecked (Vault isn't contacted)."""
    from ..secrets import _env_allowed, safe_secret_path

    out: dict[str, str] = {}
    for key, ref in (suite.auth.credentials or {}).items():
        ref = str(ref)
        if ref.startswith("env://"):
            name = ref[6:]
            out[key] = "not_allowed" if not _env_allowed(name) else ("set" if name in os.environ else "missing")
        elif ref.startswith("file://"):
            try:
                out[key] = "set" if safe_secret_path(ref[7:]).is_file() else "missing"
            except Exception:  # noqa: BLE001 - outside secrets_dir, bad path
                out[key] = "not_allowed"
        elif ref.startswith("vault://"):
            out[key] = "unchecked"
        else:
            out[key] = "literal"
    return out


@app.post("/api/suites/validate")
def validate_suite(body: SuiteIn, p: Principal = Depends(viewer)) -> dict[str, Any]:
    try:
        suite = _suite_from_body(body)
        est, warnings, scen, skipped = _estimate(suite)
        return {"valid": True, "errors": [], "warnings": warnings, "scenarios": scen, "skipped": skipped,
                "credentials": _credential_status(suite), "estimate": est}
    except SpecError as e:
        return {"valid": False, "errors": str(e).splitlines(), "warnings": [], "scenarios": [], "skipped": [],
                "credentials": {}, "estimate": None}


def _target_id_for(suite: Suite, actor: str) -> int:
    origin = origin_of(suite.target.base_url)
    with session() as s:
        t = s.scalar(select(Target).where(Target.origin == origin))
        if t is None:
            t = Target(name=suite.target.name or origin, base_url=origin, origin=origin, token=new_token(),
                       created_by=actor)
            s.add(t)
            verify_target_row(t, get_setting("allowlist", []) or [])
            s.flush()
        return t.id


@app.get("/api/suites")
def list_suites(p: Principal = Depends(viewer)) -> list[dict[str, Any]]:
    with session() as s:
        rows = s.scalars(select(SuiteRow).order_by(SuiteRow.name)).all()
    return [_suite_meta(r) for r in rows]


@app.post("/api/suites")
def create_suite(body: SuiteIn, p: Principal = Depends(editor)) -> dict[str, Any]:
    try:
        suite = _suite_from_body(body)
        resolve_suite(suite)
    except SpecError as e:
        raise HTTPException(422, str(e)) from None
    with session() as s:
        if s.scalar(select(SuiteRow).where(SuiteRow.name == suite.suite)):
            raise HTTPException(409, f"a suite named {suite.suite} already exists")
    tid = _target_id_for(suite, p.name)
    with session() as s:
        row = SuiteRow(name=suite.suite, yaml=body.yaml or suite_to_yaml(suite), target_id=tid, created_by=p.name)
        s.add(row)
        s.flush()
        sid = row.id
    audit(p.name, "suite.create", "suite", sid, name=suite.suite)
    return get_suite(sid, p)


@app.get("/api/suites/{sid}")
def get_suite(sid: int, p: Principal = Depends(viewer)) -> dict[str, Any]:
    with session() as s:
        row = s.get(SuiteRow, sid)
        if not row:
            raise HTTPException(404, "suite not found")
        s.expunge(row)
    meta = _suite_meta(row)
    try:
        suite = parse_suite(row.yaml)
        est, warnings, scen, _ = _estimate(suite)
    except SpecError as e:
        est, warnings, scen = None, [str(e)], []
    text = row.yaml
    if not _can_see_sensitive(p):
        text = _mask_literal_credentials(row.yaml)
        mask = _mask_for(p, row.yaml)
        scen, warnings = _mask_tree(scen, mask), _mask_tree(warnings, mask)
    return {**meta, "yaml": text, "resolved": {"scenarios": scen, "warnings": warnings}, "estimate": est}


def _mask_sensitive_values(suite_yaml: str, obj: Any) -> Any:
    """Replace sensitive fact values wherever they were substituted (kept for callers of the old name)."""
    return _mask_tree(obj, _masker(_sensitive_values(suite_yaml)))


def _mask_literal_credentials(text: str) -> str:
    """Viewers and runners see credential references (env://…) but not literal values, nor facts
    that a pack marks sensitive (e.g. full account numbers)."""
    from ..spec import load_pack, safe_yaml

    try:
        data = safe_yaml(text)
        creds = (data.get("auth") or {}).get("credentials") or {}
        facts = data.get("facts") or {}
        sensitive: set[str] = set()
        for name in data.get("packs") or []:
            try:
                sensitive |= {f.key for f in load_pack(str(name)).facts if f.sensitive}
            except Exception:  # noqa: BLE001 - unknown pack: nothing to mask
                continue
    except Exception:  # noqa: BLE001
        return "# suite YAML is visible to editors only\n"
    masked = False
    for k, v in creds.items():
        if isinstance(v, str) and "://" not in v:
            creds[k], masked = "********", True
    if isinstance(facts, dict):
        for k in sensitive & set(facts):
            facts[k], masked = "********", True
    if not masked:
        return text
    return "# credentials and sensitive facts are masked for your role\n" + yaml.safe_dump(data, sort_keys=False)


@app.put("/api/suites/{sid}")
def update_suite(sid: int, body: SuiteIn, p: Principal = Depends(editor)) -> dict[str, Any]:
    if not body.yaml:
        raise HTTPException(422, "send the full suite as yaml")
    try:
        suite = parse_suite(body.yaml)
        resolve_suite(suite)
    except SpecError as e:
        raise HTTPException(422, str(e)) from None
    tid = _target_id_for(suite, p.name)
    with session() as s:
        row = s.get(SuiteRow, sid)
        if not row:
            raise HTTPException(404, "suite not found")
        clash = s.scalar(select(SuiteRow).where(SuiteRow.name == suite.suite, SuiteRow.id != sid))
        if clash:
            raise HTTPException(409, f"another suite is named {suite.suite}")
        row.name, row.yaml, row.target_id, row.updated_at = suite.suite, body.yaml, tid, utcnow()
    audit(p.name, "suite.update", "suite", sid)
    return get_suite(sid, p)


@app.delete("/api/suites/{sid}")
def delete_suite(sid: int, p: Principal = Depends(editor)) -> dict[str, Any]:
    with session() as s:
        row = s.get(SuiteRow, sid)
        if not row:
            raise HTTPException(404, "suite not found")
        s.execute(delete(Schedule).where(Schedule.suite_id == sid))
        for r in s.scalars(select(Run).where(Run.suite_id == sid)):
            r.suite_id = None
        s.delete(row)
    audit(p.name, "suite.delete", "suite", sid)
    return {"deleted": True}


# ---------------------------------------------------------------- runs / jobs / reports


class RunIn(BaseModel):
    suite_id: int
    agents: list[str] | None = None
    runs: int | None = Field(default=None, ge=1, le=20)
    scenarios: list[str] | None = None


@app.get("/api/runs")
def list_runs(suite_id: int | None = None, limit: int = Query(50, ge=1, le=500),
              p: Principal = Depends(viewer)) -> list[dict[str, Any]]:
    with session() as s:
        q = select(Run).order_by(Run.id.desc()).limit(limit)
        if suite_id is not None:
            q = q.where(Run.suite_id == suite_id)
        return [run_out(r) for r in s.scalars(q)]


def client_kind(request: Request) -> str:
    """How a run was started, for the audit trail and reports: the web UI or a direct API client."""
    return "ui" if request.headers.get("x-axl-client") == "ui" else "api"


@app.post("/api/runs")
def start_run(body: RunIn, request: Request, p: Principal = Depends(runner)) -> dict[str, Any]:
    try:
        rid = create_run_for_suite_row(body.suite_id, p.name, client_kind(request), agents=body.agents, runs=body.runs,
                                       scenarios=body.scenarios)
    except RunRefused as e:
        raise _refused_for_suite(e, body.suite_id) from None
    except SpecError as e:
        raise HTTPException(422, str(e)) from None
    with session() as s:
        return run_out(s.get(Run, rid))


def _refused_for_suite(e: RunRefused, suite_id: int) -> HTTPException:
    """An unverified loopback/private target can never pass the DNS or file check in server mode: say so,
    and point at the allowlist, instead of the generic verification steps."""
    if e.code != 403 or "not verified" not in str(e):
        return _refused(e)
    try:
        with session() as s:
            row = s.get(SuiteRow, suite_id)
            text = row.yaml if row else ""
        origin = origin_of(parse_suite(text).target.base_url)
    except Exception:  # noqa: BLE001
        return _refused(e)
    host = host_of(origin)
    if not (is_loopback_host(host) or is_private_host(host)):
        return _refused(e)
    port = urlsplit(origin).port or (443 if origin.startswith("https") else 80)
    return HTTPException(403, f"target {origin} is not verified: it is on a private network or this machine, so a "
                              f"DNS record or well-known file can't prove ownership. Ask an admin to add "
                              f"{host}:{port} to the allowlist in Settings, then run again.")


@app.get("/api/runs/{rid}")
def get_run(rid: int, p: Principal = Depends(viewer)) -> dict[str, Any]:
    with session() as s:
        r = s.get(Run, rid)
        if not r:
            raise HTTPException(404, "run not found")
        jobs = [job_out(j) for j in s.scalars(select(Job).where(Job.run_id == rid).order_by(Job.id))]
        out = {"run": run_out(r), "summary": r.summary, "jobs": jobs,
               "warnings": (r.options or {}).get("warnings", []), "estimate": (r.options or {}).get("estimate"),
               "titles": (r.options or {}).get("titles", {})}
        suite_yaml = r.suite_yaml
    mask = _mask_for(p, suite_yaml)
    if mask:
        out = {**out, "summary": _mask_tree(out["summary"], mask), "jobs": _mask_tree(out["jobs"], mask),
               "warnings": _mask_tree(out["warnings"], mask), "titles": _mask_tree(out["titles"], mask)}
    return out


@app.post("/api/runs/{rid}/cancel")
def cancel(rid: int, p: Principal = Depends(runner)) -> dict[str, Any]:
    try:
        cancel_run(rid, p.name)
    except RunRefused as e:
        raise _refused(e) from None
    with session() as s:
        return run_out(s.get(Run, rid))


@app.get("/api/jobs/{jid}")
def get_job(jid: int, p: Principal = Depends(viewer)) -> dict[str, Any]:
    with session() as s:
        j = s.get(Job, jid)
        if not j:
            raise HTTPException(404, "job not found")
        run = s.get(Run, j.run_id)
        suite_yaml = run.suite_yaml if run else None
        if j.result and "job_id" in j.result:
            out = {**j.result, "status": j.status}  # the job row is the source of truth for its state
        else:
            out = JobResult(job_id=j.id, run_id=j.run_id, scenario_id=j.scenario_id, agent=j.agent,
                            repetition=j.repetition, status=j.status, outcome="error",  # type: ignore[arg-type]
                            error=(j.result or {}).get("error")).model_dump()
        if j.status in NO_OUTCOME_STATES:
            out["outcome"] = None  # queued/running: not finished; skipped/cancelled: never ran
        out["scenario_title"] = ((run.options or {}).get("titles") or {}).get(j.scenario_id) if run else None
    if not _can_see_sensitive(p):
        out = without_recordings(out)  # unredacted recordings are for editors and admins only: not even their names
    return _mask_tree(out, _mask_for(p, suite_yaml))


@app.get("/api/jobs/{jid}/recordings")
def job_recordings(jid: int, p: Principal = Depends(editor)) -> list[dict[str, Any]]:
    """Short-lived signed download links for a job's unredacted recordings (editors and admins only), so the
    browser can stream a large file to disk instead of holding it in memory."""
    with session() as s:
        j = s.get(Job, jid)
        if not j:
            raise HTTPException(404, "job not found")
        res = j.result or {}
    rel = res.get("evidence_dir")
    names = [n for n in res.get("recordings") or [] if n in RECORDING_INFO]
    if not rel or not _EVIDENCE_DIR_RE.match(str(rel)) or not names:
        return []
    base = get_config().evidence_path.resolve()
    out = []
    for name in names:
        path = f"{rel}/{name}"
        f = (base / path).resolve()
        if base not in f.parents or not f.is_file():
            continue
        info = RECORDING_INFO[name]
        out.append({"name": name, "kind": info["kind"], "label": info["label"], "how_to_open": info["how"],
                    "bytes": f.stat().st_size, "url": _recording_link(path)})
    if out:
        audit(p.name, "recording.links", "job", jid, files=[o["name"] for o in out])
    return out


def _summary_and_jobs(rid: int, mask: bool | Principal = False) -> tuple[RunSummary, list[JobResult]]:
    """The run's summary and job results; with mask, sensitive fact values are masked for callers
    below editor (mask=True masks unconditionally)."""
    with session() as s:
        r = s.get(Run, rid)
        if not r:
            raise HTTPException(404, "run not found")
        if not r.summary:
            raise HTTPException(409, "the run has not finished yet")
        raw, suite_yaml = r.summary, r.suite_yaml
    jobs = jobs_for_run(rid)
    masker = None
    if mask is True:
        masker = _mask_for(None, suite_yaml)
    elif isinstance(mask, Principal):
        masker = _mask_for(mask, suite_yaml)
    if masker is None:
        return RunSummary.model_validate(raw), jobs
    return (RunSummary.model_validate(_mask_tree(raw, masker)),
            [JobResult.model_validate(_mask_tree(j.model_dump(), masker)) for j in jobs])


@app.get("/api/runs/{rid}/report-link")
def report_link(rid: int, p: Principal = Depends(viewer)) -> dict[str, str]:
    """A short-lived signed URL, so the browser can open the report in its own tab without the token.
    For roles that see sensitive facts masked, the signature only opens the masked report."""
    _summary_and_jobs(rid)
    if _can_see_sensitive(p):
        return {"url": f"/api/runs/{rid}/report?{sign_evidence(f'report/{rid}', ttl=900)}"}
    return {"url": f"/api/runs/{rid}/report?{sign_evidence(f'report/{rid}/masked', ttl=900)}&masked=1"}


@app.get("/api/runs/{rid}/report", response_class=HTMLResponse)
def report_html(rid: int, request: Request, exp: str | None = None, sig: str | None = None,
                masked: str | None = None) -> HTMLResponse:
    scope = f"report/{rid}/masked" if masked else f"report/{rid}"
    if exp and sig and check_evidence_sig(scope, exp, sig):
        mask: bool | Principal = bool(masked)
        privileged = not masked  # the unmasked link is only ever minted for editors and admins
    else:
        mask = principal(request)  # bearer fallback; raises 401
        privileged = _can_see_sensitive(mask)
    summary, jobs = _summary_and_jobs(rid, mask)

    def url(d: str, f: str) -> str:
        path = f"{d}/{f}"
        return f"/api/evidence/{path}?{sign_evidence(path)}"

    def rec_url(d: str, f: str) -> str:
        return _recording_link(f"{d}/{f}")

    # Masked renders (viewers, runners) never list recordings, let alone link them.
    return HTMLResponse(render_html(summary, jobs, url, recording_url=rec_url if privileged else None))


@app.get("/api/runs/{rid}/report.json")
def report_json(rid: int, p: Principal = Depends(viewer)) -> dict[str, Any]:
    summary, _ = _summary_and_jobs(rid, p)
    return json.loads(summary.model_dump_json())


@app.get("/api/runs/{rid}/junit.xml")
def report_junit(rid: int, p: Principal = Depends(viewer)) -> Response:
    summary, jobs = _summary_and_jobs(rid, p)
    return Response(render_junit(summary, jobs), media_type="application/xml")


@app.get("/api/runs/{rid}/summary.md")
def report_md(rid: int, p: Principal = Depends(viewer)) -> PlainTextResponse:
    summary, _ = _summary_and_jobs(rid, p)
    return PlainTextResponse(render_markdown(summary), media_type="text/markdown")


_EVIDENCE_RE = re.compile(r"^\d+/\d+/[A-Za-z0-9_.-]{1,80}$")
_EVIDENCE_DIR_RE = re.compile(r"^\d+/\d+$")
_EVIDENCE_TYPES = {".png": "image/png", ".json": "application/json", ".yaml": "text/plain", ".html": "text/plain",
                   ".txt": "text/plain",
                   # Opt-in unredacted recordings: editors and admins only (see evidence()).
                   ".webm": "video/webm", ".zip": "application/zip", ".har": "application/json"}
_RECORDING_SUFFIXES = (".webm", ".zip", ".har")


def _recording_link(path: str) -> str:
    """A signed link that opens one recording. It signs recording/<path>, never the plain path, so no signature
    a viewer can get (masked reports sign screenshot paths) opens a recording. Mint it for editors and admins only."""
    return f"/api/evidence/{path}?{sign_evidence(recording_sig_scope(path), ttl=RECORDING_LINK_TTL_S)}"


@app.get("/api/evidence/{path:path}")
def evidence(path: str, request: Request, exp: str | None = None, sig: str | None = None) -> Response:
    if not _EVIDENCE_RE.match(path) or ".." in path:
        raise HTTPException(404, "not found")
    base = get_config().evidence_path.resolve()
    f = (base / path).resolve()
    name = path.rsplit("/", 1)[1]
    # A recording by the name asked for OR by the file it resolves to: a filesystem that maps names (Windows drops
    # a trailing dot, so 'network.har.' opens network.har) must not get one past the role check.
    is_recording = (name.lower().endswith(_RECORDING_SUFFIXES) or f.suffix.lower() in _RECORDING_SUFFIXES
                    or f.name.lower() in RECORDING_INFO)
    who: Principal | None = None
    signed_scope = recording_sig_scope(path) if is_recording else path
    if not (exp and sig and check_evidence_sig(signed_scope, exp, sig)):
        who = principal(request)  # falls back to bearer auth; raises 401
        if is_recording and not _can_see_sensitive(who):
            raise HTTPException(403, "recordings are stored unredacted: only editors and admins can open them")
    # Serve exactly the file named, nothing a name mapping turned it into.
    if base not in f.parents or f.name != name or not f.is_file() or f.suffix not in _EVIDENCE_TYPES:
        raise HTTPException(404, "not found")
    if is_recording:
        audit(who.name if who else "signed link", "recording.download", "job", path.split("/")[1], file=f.name)
        return FileResponse(f, media_type=_EVIDENCE_TYPES[f.suffix],
                            headers={"Content-Disposition": f'attachment; filename="{f.name}"',
                                     "Cache-Control": "private, no-store"})
    # Text evidence is served as text/plain + attachment so captured HTML never renders in our origin.
    headers = {} if f.suffix == ".png" else {"Content-Disposition": f'attachment; filename="{f.name}"'}
    if f.name == "result.json" and not (who is not None and _can_see_sensitive(who)):
        # The stored job result lists its recordings and the job log's notes about them. Below editor they're
        # left out, as /api/jobs/{id} leaves them out.
        try:
            data = json.loads(f.read_text(encoding="utf-8", errors="replace"))
        except ValueError:
            raise HTTPException(404, "not found") from None
        body = json.dumps(without_recordings(data) if isinstance(data, dict) else data, indent=1)
        mask = None
        if who is not None:
            with session() as s:
                run = s.get(Run, int(path.split("/", 1)[0]))
                mask = _mask_for(who, run.suite_yaml if run else None)
        return Response(mask(body) if mask else body, media_type=_EVIDENCE_TYPES[f.suffix], headers=headers)
    if who is not None and f.suffix != ".png" and not _can_see_sensitive(who):
        # Signed links only ever point at screenshots; text evidence fetched by a viewer is masked.
        with session() as s:
            run = s.get(Run, int(path.split("/", 1)[0]))
            mask = _mask_for(who, run.suite_yaml if run else None)
        if mask:
            body = mask(f.read_text(encoding="utf-8", errors="replace"))
            return Response(body, media_type=_EVIDENCE_TYPES[f.suffix], headers=headers)
    return FileResponse(f, media_type=_EVIDENCE_TYPES[f.suffix], headers=headers)


# ---------------------------------------------------------------- schedules


class ScheduleIn(BaseModel):
    suite_id: int
    cron: str = Field(max_length=100)
    alert_webhook: str | None = Field(default=None, max_length=500)
    alert_on: str = "gate_fail"
    enabled: bool = True


def _mask_url(url: str | None) -> str | None:
    if not url:
        return url
    from urllib.parse import urlsplit as _us

    u = _us(url)
    return f"{u.scheme}://{u.hostname}/…"


def schedule_out(sc: Schedule, suite_name: str | None, role: str = "admin") -> dict[str, Any]:
    return {"id": sc.id, "suite_id": sc.suite_id, "suite": suite_name, "cron": sc.cron, "enabled": sc.enabled,
            "next_run_at": iso(sc.next_run_at), "last_run_at": iso(sc.last_run_at),
            "alert_webhook": sc.alert_webhook if RANK[role] >= RANK["editor"] else _mask_url(sc.alert_webhook), "alert_on": sc.alert_on}


def _check_schedule(body: ScheduleIn) -> None:
    if not valid_cron(body.cron):
        raise HTTPException(422, "cron must be a 5-field expression, e.g. '0 2 * * *' (02:00 UTC daily)")
    if body.alert_on not in ("always", "gate_fail", "regression"):
        raise HTTPException(422, "alert_on must be always, gate_fail or regression")
    if body.alert_webhook:
        try:
            validate_webhook(body.alert_webhook)
        except WebhookError as e:
            raise HTTPException(422, str(e)) from None


@app.get("/api/schedules")
def list_schedules(p: Principal = Depends(viewer)) -> list[dict[str, Any]]:
    with session() as s:
        rows = s.execute(select(Schedule, SuiteRow.name).join(SuiteRow, SuiteRow.id == Schedule.suite_id)).all()
        return [schedule_out(sc, name, p.role) for sc, name in rows]


@app.post("/api/schedules")
def create_schedule(body: ScheduleIn, p: Principal = Depends(editor)) -> dict[str, Any]:
    _check_schedule(body)
    with session() as s:
        suite = s.get(SuiteRow, body.suite_id)
        if not suite:
            raise HTTPException(404, "suite not found")
        sc = Schedule(suite_id=body.suite_id, cron=body.cron, enabled=body.enabled, alert_webhook=body.alert_webhook,
                      alert_on=body.alert_on, next_run_at=next_time(body.cron), created_by=p.name)
        s.add(sc)
        s.flush()
        out = schedule_out(sc, suite.name)
    audit(p.name, "schedule.create", "schedule", out["id"], cron=body.cron)
    return out


@app.put("/api/schedules/{sid}")
def update_schedule(sid: int, body: ScheduleIn, p: Principal = Depends(editor)) -> dict[str, Any]:
    _check_schedule(body)
    with session() as s:
        sc = s.get(Schedule, sid)
        if not sc:
            raise HTTPException(404, "schedule not found")
        suite = s.get(SuiteRow, body.suite_id)
        if not suite:
            raise HTTPException(404, "suite not found")
        sc.suite_id, sc.cron, sc.enabled = body.suite_id, body.cron, body.enabled
        sc.alert_webhook, sc.alert_on, sc.next_run_at = body.alert_webhook, body.alert_on, next_time(body.cron)
        out = schedule_out(sc, suite.name)
    audit(p.name, "schedule.update", "schedule", sid)
    return out


@app.delete("/api/schedules/{sid}")
def delete_schedule(sid: int, p: Principal = Depends(editor)) -> dict[str, Any]:
    with session() as s:
        sc = s.get(Schedule, sid)
        if not sc:
            raise HTTPException(404, "schedule not found")
        s.delete(sc)
    audit(p.name, "schedule.delete", "schedule", sid)
    return {"deleted": True}


# ---------------------------------------------------------------- settings / budget / kill switch


class SettingsIn(BaseModel):
    daily_budget_usd: float | None = Field(default=None, ge=0, le=100_000)
    per_run_budget_usd: float | None = Field(default=None, ge=0, le=100_000)
    data_mode: str | None = None
    identify_traffic: bool | None = None
    judge_model: str | None = Field(default=None, max_length=120)
    judge_authority: str | None = None
    allowlist: list[str] | None = None
    default_agents: list[str] | None = None


@app.get("/api/settings")
def get_settings(p: Principal = Depends(viewer)) -> dict[str, Any]:
    return all_settings()


@app.put("/api/settings")
def put_settings(body: SettingsIn, p: Principal = Depends(admin)) -> dict[str, Any]:
    from ..settings import validate_settings

    try:
        changes = validate_settings(body.model_dump(exclude_none=True))
    except ValueError as e:
        raise HTTPException(422, str(e)) from None
    for k, v in changes.items():
        set_setting(k, v)
    audit(p.name, "settings.update", "settings", None, **changes)
    return all_settings()


class KillIn(BaseModel):
    enabled: bool


@app.post("/api/kill-switch")
def kill_switch(body: KillIn, p: Principal = Depends(admin)) -> dict[str, Any]:
    from ..orchestrator import set_kill_switch

    cancelled = set_kill_switch(body.enabled, p.name)
    return {"kill_switch": body.enabled, "runs_cancelled": cancelled}


@app.get("/api/budget")
def budget(p: Principal = Depends(viewer)) -> dict[str, Any]:
    return budget_info()


# ---------------------------------------------------------------- tokens / audit


class TokenIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    role: str


@app.get("/api/tokens")
def list_tokens(p: Principal = Depends(admin)) -> list[dict[str, Any]]:
    with session() as s:
        return [{"id": t.id, "name": t.name, "role": t.role, "created_at": iso(t.created_at),
                 "last_used_at": iso(t.last_used_at), "revoked": t.revoked}
                for t in s.scalars(select(ApiToken).order_by(ApiToken.id))]


@app.post("/api/tokens")
def new_api_token(body: TokenIn, p: Principal = Depends(admin)) -> dict[str, Any]:
    if body.role not in ROLES:
        raise HTTPException(422, f"role must be one of {', '.join(ROLES)}")
    tid, token = create_token(body.name, body.role)
    audit(p.name, "token.create", "token", tid, role=body.role, name=body.name)
    return {"id": tid, "token": token}


@app.delete("/api/tokens/{tid}")
def revoke_token(tid: int, p: Principal = Depends(admin)) -> dict[str, Any]:
    with session() as s:
        t = s.get(ApiToken, tid)
        if not t:
            raise HTTPException(404, "token not found")
        active_admins = s.scalar(select(func.count()).select_from(ApiToken).where(
            ApiToken.role == "admin", ApiToken.revoked.is_(False)))
        if t.role == "admin" and not t.revoked and active_admins <= 1:
            raise HTTPException(409, "cannot revoke the last admin token")
        t.revoked = True
    audit(p.name, "token.revoke", "token", tid)
    return {"revoked": True}


# ---------------------------------------------------------------- first run and server setup


@app.get("/api/setup")
def setup_status() -> dict[str, Any]:
    """No sign-in needed: whether this server still waits for its first admin (see firstrun.py)."""
    from ..firstrun import needs_setup

    return {"needs_setup": needs_setup()}


class SetupClaimIn(BaseModel):
    code: str = Field(min_length=8, max_length=100)
    name: str = Field(min_length=1, max_length=100)


@app.post("/api/setup/claim")
def setup_claim(body: SetupClaimIn) -> dict[str, Any]:
    """No sign-in needed: trade the one-time setup code for the first admin's sign-in."""
    from ..firstrun import SetupError, claim

    try:
        tid, token = claim(body.code, body.name)
    except SetupError as e:
        raise HTTPException(e.code, str(e)) from None
    return {"id": tid, "token": token, "name": body.name.strip()[:100], "role": "admin"}


def _connection_rows() -> dict[str, Any]:
    from .. import keystore
    from ..gateway import PROVIDER_LABELS, provider_available

    cfg = get_config()
    keystore.load()
    models = []
    for provider, env in keystore.MODEL_KEYS.items():
        state: str = keystore.status(env)
        if provider == "anthropic" and state == "missing" and os.environ.get("ANTHROPIC_AUTH_TOKEN"):
            state = "environment"
        ok, why = provider_available(provider)
        if provider == "anthropic" and ok and state == "missing":
            state = "cli"  # signed in with the Anthropic CLI (`ant auth login`) on the server
        if provider == "gemini" and state == "missing" and os.environ.get("GOOGLE_API_KEY"):
            state = "environment"
        models.append({"provider": provider, "label": PROVIDER_LABELS[provider], "env": env, "status": state,
                       "available": ok, "reason": why})
    ok, why = provider_available("ollama")
    logins = sorted({n for n in os.environ if keystore.kind(n) == "login"} | set(keystore.saved_names()))
    return {
        "models": models,
        "ollama": {"label": PROVIDER_LABELS["ollama"], "base_url": cfg.ollama_base_url, "available": ok,
                   "reason": why},
        "logins": [{"name": n, "status": keystore.status(n)} for n in logins if keystore.kind(n) == "login"],
        "login_patterns": cfg.secret_env_allowlist,
        "data_mode": get_setting("data_mode", cfg.data_mode),
        "separate_workers": cfg.server.embedded_workers == 0,
    }


@app.get("/api/connections")
def connections(p: Principal = Depends(admin)) -> dict[str, Any]:
    """Model keys and test logins: names and where each comes from, never a value."""
    return _connection_rows()


class SecretIn(BaseModel):
    value: str = Field(min_length=1, max_length=4096)


@app.put("/api/connections/{name}")
def save_connection(name: str, body: SecretIn, p: Principal = Depends(admin)) -> dict[str, Any]:
    from .. import keystore

    try:
        keystore.save(name, body.value)
    except keystore.KeystoreError as e:
        raise HTTPException(422, str(e)) from None
    audit(p.name, "secret.save", "secret", name, kind=keystore.kind(name))  # the name only, never the value
    return _connection_rows()


@app.delete("/api/connections/{name}")
def delete_connection(name: str, p: Principal = Depends(admin)) -> dict[str, Any]:
    from .. import keystore

    if not keystore.delete(name):
        raise HTTPException(404, f"{name} isn't saved here (values set in the server's environment are "
                                 "changed there)")
    audit(p.name, "secret.delete", "secret", name)
    return _connection_rows()


class CheckIn(BaseModel):
    provider: str = Field(pattern=r"^(anthropic|openai|gemini|ollama)$")


@app.post("/api/connections/check")
def check_connection(body: CheckIn, p: Principal = Depends(admin)) -> dict[str, Any]:
    """A free call to the provider (listing models) with the server's credentials."""
    from ..gateway import check_provider

    ok, message = check_provider(body.provider)
    return {"provider": body.provider, "ok": ok, "message": message}


@app.get("/api/audit")
def audit_log(limit: int = Query(100, ge=1, le=1000), p: Principal = Depends(admin)) -> list[dict[str, Any]]:
    with session() as s:
        return [{"id": a.id, "at": iso(a.at), "actor": a.actor, "action": a.action, "object_type": a.object_type,
                 "object_id": a.object_id, "details": a.details}
                for a in s.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(limit))]


# ---------------------------------------------------------------- web UI


@app.get("/", include_in_schema=False)
def ui_index() -> Response:
    index = WEB_DIST / "index.html"
    if index.is_file():
        return FileResponse(index, media_type="text/html")
    return HTMLResponse("<h1>AX Launchpad</h1><p>The web UI is not built. Run <code>npm run build</code> in "
                        "<code>web/</code>. The API is at <a href='/api/docs'>/api/docs</a>.</p>")


@app.get("/assets/{name}", include_in_schema=False)
def ui_asset(name: str) -> Response:
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,120}", name):
        raise HTTPException(404, "not found")
    f = (WEB_DIST / "assets" / name).resolve()
    if (WEB_DIST / "assets").resolve() not in f.parents or not f.is_file():
        raise HTTPException(404, "not found")
    return FileResponse(f, headers={"Cache-Control": "public, max-age=31536000, immutable"})


@app.get("/favicon.svg", include_in_schema=False)
def favicon() -> Response:
    f = WEB_DIST / "favicon.svg"
    if f.is_file():
        return FileResponse(f)
    return Response(status_code=404)


app.add_middleware(SecurityHeaders)
app.add_middleware(BodyGuard)  # added last = outermost: runs before anything reads the body
