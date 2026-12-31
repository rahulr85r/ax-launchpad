# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Workers claim queued jobs from the database. Run them embedded in `axl serve`, as separate
`axl worker` processes for scale, or inline for `axl run` (CI)."""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import uuid
from collections.abc import Callable

from sqlalchemy import select

from . import keystore
from .browser import BrowserPool, sweep_private_tmp
from .config import get_config
from .db import Run, Target, claim_job, kill_switch_on, requeue_stale_jobs, session
from .orchestrator import maybe_finalize
from .runner import run_job
from .verification import concurrency_limit

log = logging.getLogger("axl.worker")
MAX_BACKOFF_S = 30.0
SHUTDOWN_GRACE_S = 60.0  # on stop, how long running jobs get to finish before they are cancelled


def worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"


def _target_limits() -> dict[str, int]:
    with session() as s:
        return {t.origin: concurrency_limit(t) for t in s.scalars(select(Target))}


async def worker_loop(concurrency: int = 2, stop: asyncio.Event | None = None,
                      only_run: int | None = None, on_job_done: Callable[[int], None] | None = None) -> None:
    """Run up to `concurrency` jobs at a time until `stop` is set (or, with only_run, until that run ends).
    A database error (locked, connection dropped) is logged and retried with backoff; it never ends the loop
    or takes the browser away from jobs that are still running."""
    wid = worker_id()
    pool = BrowserPool()
    stop = stop or asyncio.Event()
    sem = asyncio.Semaphore(max(1, concurrency))
    running: set[asyncio.Task] = set()
    stale_tick = 0
    failures = 0
    try:
        await asyncio.to_thread(sweep_private_tmp)  # CDP profiles / SDK logs left by crashed workers
    except Exception:
        log.exception("could not sweep leftover browser profiles")

    async def _go(job_id: int, run_id: int) -> None:
        try:
            await run_job(job_id, pool, wid)
        except Exception:
            log.exception("job %s crashed", job_id)
        finally:
            sem.release()
            try:
                maybe_finalize(run_id)
            except Exception:
                log.exception("finalise failed for run %s", run_id)
            if on_job_done:
                try:
                    on_job_done(job_id)
                except Exception:
                    log.exception("on_job_done failed for job %s", job_id)

    try:
        while not stop.is_set():
            held = False
            try:
                if only_run is not None and _run_finished(only_run) and not running:
                    break
                if kill_switch_on():
                    await asyncio.sleep(2)
                    continue
                stale_tick += 1
                if stale_tick % 30 == 0:
                    for rid in requeue_stale_jobs(max_attempts=get_config().max_job_attempts):
                        maybe_finalize(rid)
                await sem.acquire()
                held = True
                keystore.load()  # keys and test logins an admin saved in Server setup since the last job
                job = claim_job(wid, _target_limits(), run_id=only_run)
                if job is None:
                    sem.release()
                    held = False
                    if only_run is not None and not running:
                        maybe_finalize(only_run)
                    failures = 0
                    await asyncio.sleep(0.5 if running else 1.0)
                    continue
                held = False  # the job task releases it
                t = asyncio.create_task(_go(job.id, job.run_id))
                running.add(t)
                t.add_done_callback(running.discard)
                failures = 0
            except Exception:
                if held:
                    sem.release()
                failures += 1
                delay = min(MAX_BACKOFF_S, 0.5 * 2 ** min(failures, 6))
                log.exception("worker loop error (attempt %s); retrying in %.1fs", failures, delay)
                await asyncio.sleep(delay)
        # Stopping: let running jobs finish (bounded), then cancel the rest.
        if running:
            _done, pending = await asyncio.wait(set(running), timeout=SHUTDOWN_GRACE_S)
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.wait(pending, timeout=30)
    except BaseException:
        # Cancelled (Ctrl-C, shutdown): stop the jobs first, so the browser never closes under them.
        for t in running:
            t.cancel()
        if running:
            await asyncio.wait(set(running), timeout=30)
        raise
    finally:
        await pool.close()


def _run_finished(run_id: int) -> bool:
    with session() as s:
        run = s.get(Run, run_id)
        return run is None or run.status in ("completed", "failed", "cancelled", "budget_exceeded")
