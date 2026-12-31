# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Persistence: SQLite by default, Postgres via AXL_DATABASE_URL for multi-worker installs."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets as pysecrets
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    create_engine,
    event,
    func,
    select,
    update,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker

from .config import get_config

log = logging.getLogger("axl.db")

def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def iso(dt: datetime | None) -> str | None:
    return dt.replace(microsecond=0).isoformat() + "Z" if dt else None


class Base(DeclarativeBase):
    pass


class Target(Base):
    __tablename__ = "targets"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    base_url: Mapped[str] = mapped_column(String(500))
    origin: Mapped[str] = mapped_column(String(500), unique=True, index=True)
    token: Mapped[str] = mapped_column(String(100))
    verification_status: Mapped[str] = mapped_column(String(20), default="pending")
    verification_method: Mapped[str | None] = mapped_column(String(20), nullable=True)
    verification_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    scope: Mapped[dict] = mapped_column(JSON, default=dict)
    created_by: Mapped[str] = mapped_column(String(100), default="system")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SuiteRow(Base):
    __tablename__ = "suites"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    yaml: Mapped[str] = mapped_column(Text)
    target_id: Mapped[int | None] = mapped_column(ForeignKey("targets.id"), nullable=True)
    created_by: Mapped[str] = mapped_column(String(100), default="system")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Run(Base):
    __tablename__ = "runs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    suite_id: Mapped[int | None] = mapped_column(ForeignKey("suites.id"), nullable=True, index=True)
    suite_name: Mapped[str] = mapped_column(String(100), index=True)
    suite_yaml: Mapped[str] = mapped_column(Text)  # snapshot (facts rendered at job time)
    target_origin: Mapped[str] = mapped_column(String(500))
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    trigger: Mapped[str] = mapped_column(String(20), default="cli")
    created_by: Mapped[str] = mapped_column(String(100), default="system")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    total_jobs: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    readiness: Mapped[float | None] = mapped_column(Float, nullable=True)
    gate_passed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    summary: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    schedule_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    options: Mapped[dict] = mapped_column(JSON, default=dict)


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("runs.id"), index=True)
    scenario_id: Mapped[str] = mapped_column(String(100))
    agent: Mapped[str] = mapped_column(String(100))
    repetition: Mapped[int] = mapped_column(Integer, default=1)
    target_origin: Mapped[str] = mapped_column(String(500), index=True)
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    claimed_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    result: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class Schedule(Base):
    __tablename__ = "schedules"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    suite_id: Mapped[int] = mapped_column(ForeignKey("suites.id"), index=True)
    cron: Mapped[str] = mapped_column(String(100))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    alert_webhook: Mapped[str | None] = mapped_column(String(500), nullable=True)
    alert_on: Mapped[str] = mapped_column(String(20), default="gate_fail")
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[str] = mapped_column(String(100), default="system")


class Spend(Base):
    __tablename__ = "spend"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    day: Mapped[str] = mapped_column(String(10), index=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    run_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    job_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    provider: Mapped[str] = mapped_column(String(30))
    model: Mapped[str] = mapped_column(String(100))
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    purpose: Mapped[str] = mapped_column(String(20), default="agent")  # agent | judge


class ApiToken(Base):
    __tablename__ = "api_tokens"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    role: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)


class AuditLog(Base):
    __tablename__ = "audit_log"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(100))
    action: Mapped[str] = mapped_column(String(50))
    object_type: Mapped[str | None] = mapped_column(String(30), nullable=True)
    object_id: Mapped[str | None] = mapped_column(String(50), nullable=True)
    details: Mapped[dict] = mapped_column(JSON, default=dict)


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(50), primary_key=True)
    value: Mapped[Any] = mapped_column(JSON)


# ---------------------------------------------------------------- engine / sessions

_engine: Engine | None = None
_Session: sessionmaker[Session] | None = None


def get_engine() -> Engine:
    global _engine, _Session
    if _engine is None:
        url = get_config().db_url
        kwargs: dict[str, Any] = {"future": True}
        if url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False, "timeout": 30}
        _engine = create_engine(url, **kwargs)
        if url.startswith("sqlite"):

            @event.listens_for(_engine, "connect")
            def _pragma(dbapi_conn, _):
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA busy_timeout=30000")
                cur.execute("PRAGMA foreign_keys=ON")
                cur.close()

        Base.metadata.create_all(_engine)
        _Session = sessionmaker(_engine, expire_on_commit=False)
        _seed_settings()
    return _engine


def reset_engine() -> None:
    """Testing helper: drop the cached engine so a new config/database takes effect."""
    global _engine, _Session
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _Session = None


@contextmanager
def session() -> Iterator[Session]:
    get_engine()
    assert _Session is not None
    s = _Session()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


# ---------------------------------------------------------------- settings

RUNTIME_SETTINGS = (
    "daily_budget_usd",
    "per_run_budget_usd",
    "data_mode",
    "identify_traffic",
    "judge_model",
    "judge_authority",
    "allowlist",
    "default_agents",
)


CLAIM_LOCK = "_claim_lock"  # a hidden settings row: claimers serialise on it (see claim_job)
_SKIP = object()


def _seed_value(key: str, value: Any) -> Any:
    """`value` as `axl settings set` would accept it. Invalid entries of a list are dropped; an invalid value
    falls back to the built-in default (with a warning) instead of being stored."""
    from .settings import validate_settings  # settings imports db: import here

    def check(v: Any) -> Any:
        if v is None:
            return None
        return validate_settings({key: v}).get(key)

    try:
        return check(value)
    except ValueError as e:
        problem = str(e)
    if isinstance(value, list):
        kept = []
        for item in value:
            try:
                kept.extend(check([item]) or [])
            except ValueError:
                pass
        log.warning("axl.yaml %s: %s; using only the valid entries %s", key, problem, kept)
        return kept
    field = type(get_config()).model_fields.get(key)
    default = field.default if field is not None else None
    try:
        default = check(default)
    except ValueError:
        log.warning("axl.yaml %s: %s; not seeded", key, problem)
        return _SKIP
    log.warning("axl.yaml %s: %s; using the default %r instead", key, problem, default)
    return default


def _seed_settings() -> None:
    cfg = get_config()
    with session() as s:
        existing = {row.key for row in s.scalars(select(Setting))}
        for key in RUNTIME_SETTINGS:
            if key not in existing:
                value = _seed_value(key, getattr(cfg, key))
                if value is not _SKIP:
                    s.add(Setting(key=key, value=value))
        if "kill_switch" not in existing:
            s.add(Setting(key="kill_switch", value=False))
        if CLAIM_LOCK not in existing:
            s.add(Setting(key=CLAIM_LOCK, value=0))


def get_setting(key: str, default: Any = None) -> Any:
    with session() as s:
        row = s.get(Setting, key)
        return row.value if row is not None else default


def all_settings() -> dict[str, Any]:
    with session() as s:
        return {row.key: row.value for row in s.scalars(select(Setting)) if not row.key.startswith("_")}


def set_setting(key: str, value: Any) -> None:
    json.dumps(value)  # must be JSON-serialisable
    with session() as s:
        row = s.get(Setting, key)
        if row is None:
            s.add(Setting(key=key, value=value))
        else:
            row.value = value


def kill_switch_on() -> bool:
    return bool(get_setting("kill_switch", False))


# ---------------------------------------------------------------- audit / tokens


def audit(actor: str, action: str, object_type: str | None = None, object_id: Any = None, **details: Any) -> None:
    with session() as s:
        s.add(
            AuditLog(
                actor=actor,
                action=action,
                object_type=object_type,
                object_id=None if object_id is None else str(object_id),
                details=details,
            )
        )


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


ROLES = ("viewer", "runner", "editor", "admin")


def create_token(name: str, role: str) -> tuple[int, str]:
    if role not in ROLES:
        raise ValueError(f"role must be one of {', '.join(ROLES)}")
    token = "axl_" + pysecrets.token_urlsafe(32)
    with session() as s:
        row = ApiToken(name=name[:100], token_hash=hash_token(token), role=role)
        s.add(row)
        s.flush()
        return row.id, token


def lookup_token(token: str) -> ApiToken | None:
    if not token or len(token) > 200:
        return None
    with session() as s:
        row = s.scalar(select(ApiToken).where(ApiToken.token_hash == hash_token(token)))
        if row is None or row.revoked:
            return None
        row.last_used_at = utcnow()
        return row


def count_tokens() -> int:
    with session() as s:
        return s.scalar(select(func.count()).select_from(ApiToken).where(ApiToken.revoked.is_(False))) or 0


# ---------------------------------------------------------------- job queue helpers


INLINE_TRIGGER = "cli"


def claim_job(worker_id: str, max_per_target: dict[str, int] | None = None, run_id: int | None = None) -> Job | None:
    """Claim the oldest queued job. Claims are serialised (a write lock on one row, taken first), so the
    per-target concurrency count can't be raced by two workers on SQLite or Postgres."""
    with session() as s:
        # First statement: a write. SQLite takes its write lock here, Postgres a row lock; both hold it to commit.
        if s.execute(update(Setting).where(Setting.key == CLAIM_LOCK).values(value=0)).rowcount == 0:
            s.add(Setting(key=CLAIM_LOCK, value=0))
            s.flush()
        running = dict(
            s.execute(
                select(Job.target_origin, func.count())
                .where(Job.status.in_(("claimed", "running")))
                .group_by(Job.target_origin)
            ).all()
        )
        q = (select(Job).join(Run, Run.id == Job.run_id)
             .where(Job.status == "queued", Run.status.in_(("queued", "running"))))
        # `axl run` executes its own jobs in-process (run_id given); shared workers must not take them.
        q = q.where(Job.run_id == run_id) if run_id is not None else q.where(Run.trigger != INLINE_TRIGGER)
        candidates = s.scalars(q.order_by(Job.id).limit(50)).all()
        for job in candidates:
            limit = (max_per_target or {}).get(job.target_origin)
            if limit is not None and running.get(job.target_origin, 0) >= limit:
                continue
            res = s.execute(
                update(Job)
                .where(Job.id == job.id, Job.status == "queued")
                .values(status="claimed", claimed_by=worker_id, heartbeat_at=utcnow(), attempts=Job.attempts + 1)
            )
            if res.rowcount == 1:
                s.flush()
                s.refresh(job)
                return job
    return None


# ---------------------------------------------------------------- `axl run` ownership

OWNER_KEY = "_owner"
TERMINAL = ("completed", "failed", "cancelled", "budget_exceeded")


def mark_cli_owner(run_id: int) -> None:
    """Record that this process (host, pid) runs `run_id` inline, so a later process can tell it died."""
    with session() as s:
        run = s.get(Run, run_id)
        if run is not None:
            run.options = {**(run.options or {}), OWNER_KEY: {"host": socket.gethostname(), "pid": os.getpid()}}


def release_cli_run(run_id: int, reason: str = "the `axl run` process running it stopped") -> bool:
    """Close an inline (`axl run`) run whose process is stopping or gone: its queued and claimed jobs are
    cancelled, its running jobs closed as errors, and the run is finalised as cancelled. Call it from the
    process's SIGTERM handler, or from any process once the owner is known to be dead. Returns True if the
    run was still open."""
    now = utcnow()
    with session() as s:
        run = s.get(Run, run_id)
        if run is None or run.status in TERMINAL or run.status == "finalizing":
            return False
        run.status = "cancelled"
        for job in s.scalars(select(Job).where(Job.run_id == run_id,
                                               Job.status.in_(("queued", "claimed", "running")))):
            job.status = "cancelled" if job.status in ("queued", "claimed") else "error"
            job.finished_at = now
            if job.status == "error":
                job.result = {**(job.result or {}), "error": reason} if isinstance(job.result, dict) \
                    else {"error": reason}
    try:
        from .orchestrator import maybe_finalize  # orchestrator imports db: import here

        maybe_finalize(run_id)
    except Exception:
        log.exception("could not finalise released run %s", run_id)
    return True


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def recover_dead_cli_runs(stale_seconds: int = 300) -> set[int]:
    """Release open inline runs whose `axl run` process is gone: its pid is dead (same host), or (another
    host, or no owner recorded) nothing in the run has moved for `stale_seconds`. Returns the runs released."""
    host, cutoff = socket.gethostname(), utcnow().timestamp() - stale_seconds
    dead: list[int] = []
    with session() as s:
        runs = s.scalars(select(Run).where(Run.trigger == INLINE_TRIGGER, Run.status.in_(("queued", "running")))).all()
        for run in runs:
            owner = (run.options or {}).get(OWNER_KEY) or {}
            pid = owner.get("pid")
            if owner.get("host") == host and isinstance(pid, int):
                if pid != os.getpid() and not _pid_alive(pid):
                    dead.append(run.id)
                continue
            # No pid to check: go by activity, but a run may just be waiting for its target's concurrency slot.
            busy = s.scalar(select(func.count()).select_from(Job).where(
                Job.target_origin == run.target_origin, Job.status.in_(("claimed", "running"))))
            if busy:
                continue
            last = s.scalar(select(func.max(func.coalesce(Job.heartbeat_at, Job.finished_at)))
                            .where(Job.run_id == run.id))
            moved = max(t.timestamp() for t in (last, run.started_at, run.created_at) if t is not None)
            if moved < cutoff - stale_seconds:  # twice the stale time without a sign of life
                dead.append(run.id)
    return {rid for rid in dead if release_cli_run(rid)}


def requeue_stale_jobs(stale_seconds: int = 300, max_attempts: int = 2) -> set[int]:
    """Requeue jobs whose worker stopped heartbeating. Returns runs with jobs closed as errors (to finalise)."""
    cutoff = utcnow().timestamp() - stale_seconds
    closed: set[int] = set()
    with session() as s:
        rows = s.execute(select(Job, Run.trigger).join(Run, Run.id == Job.run_id)
                         .where(Job.status.in_(("claimed", "running")))).all()
        for job, trigger in rows:
            if job.heartbeat_at and job.heartbeat_at.timestamp() < cutoff:
                if trigger == INLINE_TRIGGER:
                    # Only the `axl run` process that created the run executes it; if that process
                    # died, nobody else will, so close the job instead of requeueing it forever.
                    job.status = "error"
                    job.finished_at = utcnow()
                    job.result = {"error": "the `axl run` process running this job stopped"}
                    closed.add(job.run_id)
                elif job.attempts >= max_attempts:
                    job.status = "error"
                    job.finished_at = utcnow()
                    job.result = {"error": "worker stopped responding; job abandoned after retries"}
                    closed.add(job.run_id)
                else:
                    job.status = "queued"
                    job.claimed_by = None
    try:
        recover_dead_cli_runs(stale_seconds)  # their queued jobs would otherwise wait forever
    except Exception:
        log.exception("could not check for runs left by stopped `axl run` processes")
    return closed
