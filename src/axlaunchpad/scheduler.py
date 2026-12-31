# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Cron schedules. Safe with several control-plane replicas: each due schedule is claimed with a
conditional UPDATE (compare-and-set on next_run_at), so exactly one replica starts each run. The lease
only keeps idle replicas from all scanning at once."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
from datetime import timedelta

from croniter import croniter
from sqlalchemy import select, update

from .db import Schedule, Setting, audit, session, utcnow
from .orchestrator import RunRefused, create_run_for_suite_row
from .spec import SpecError

log = logging.getLogger("axl.scheduler")
LEASE_KEY = "_scheduler_lease"
HOLDER = f"{socket.gethostname()}-{os.getpid()}"


def valid_cron(expr: str) -> bool:
    return croniter.is_valid(expr) and len(expr.split()) == 5


def next_time(expr: str):
    return croniter(expr, utcnow()).get_next(type(utcnow()))


def _take_lease(seconds: int = 60) -> bool:
    now = utcnow()
    with session() as s:
        row = s.get(Setting, LEASE_KEY)
        if row is None:
            s.add(Setting(key=LEASE_KEY, value={"holder": HOLDER, "until": (now + timedelta(seconds=seconds)).isoformat()}))
            return True
        val = row.value or {}
        until = val.get("until")
        if val.get("holder") == HOLDER or not until or until < now.isoformat():
            row.value = {"holder": HOLDER, "until": (now + timedelta(seconds=seconds)).isoformat()}
            return True
        return False


def tick() -> list[int]:
    """Start every due schedule once. Returns the run ids created."""
    if not _take_lease():
        return []
    created = []
    now = utcnow()
    with session() as s:
        due = s.scalars(select(Schedule).where(Schedule.enabled.is_(True))).all()
        due = [(d.id, d.suite_id, d.cron, d.next_run_at) for d in due]
    for sid, suite_id, cron, next_at in due:
        if next_at is None:
            with session() as s:
                s.get(Schedule, sid).next_run_at = next_time(cron)
            continue
        if next_at > now:
            continue
        if not _claim(sid, next_at, cron, now):
            continue  # another replica claimed this firing
        try:
            run_id = create_run_for_suite_row(suite_id, "scheduler", "schedule", schedule_id=sid)
            created.append(run_id)
        except (RunRefused, SpecError) as e:
            audit("scheduler", "schedule.skipped", "schedule", sid, reason=str(e)[:500])
            from .alerts import send_schedule_skipped_alert

            send_schedule_skipped_alert(sid, str(e))
    return created


def _claim(sid: int, due_at, cron: str, now) -> bool:
    """Move next_run_at forward only if nobody else already did: the row count says who won."""
    with session() as s:
        res = s.execute(
            update(Schedule)
            .where(Schedule.id == sid, Schedule.next_run_at == due_at)
            .values(next_run_at=next_time(cron), last_run_at=now)
        )
        return res.rowcount == 1


async def scheduler_loop(stop: asyncio.Event, interval: float = 30.0) -> None:
    while not stop.is_set():
        try:
            tick()
        except Exception:
            log.exception("scheduler tick failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except TimeoutError:
            pass
