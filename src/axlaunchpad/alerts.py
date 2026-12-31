# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Webhook alerts for scheduled runs (Slack/Teams-compatible JSON with a `text` field)."""

from __future__ import annotations

import threading
from urllib.parse import urlsplit

import httpx

from . import verification
from .config import get_config
from .db import Run, Schedule, audit, get_setting, session
from .models import RunSummary
from .verification import host_allowlisted, is_loopback_host, is_private_host, resolves


class WebhookError(ValueError):
    pass


def validate_webhook(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host:
        raise WebhookError("webhook URL needs a host")
    allowlist = get_setting("allowlist", []) or []
    port = parts.port or (443 if parts.scheme == "https" else 80)
    # A shared server doesn't trust loopback: a webhook to a local service needs an explicit host:port entry.
    local_ok = is_loopback_host(host) and (not verification.SERVER_MODE
                                           or host_allowlisted(host, [e for e in allowlist if ":" in e], port))
    if parts.scheme != "https" and not (parts.scheme == "http" and local_ok):
        raise WebhookError("webhooks must use https (http is allowed only for localhost"
                           + (", with a host:port allowlist entry on a shared server)" if verification.SERVER_MODE
                              else ")"))
    if parts.username or parts.password:
        raise WebhookError("put webhook secrets in the path or query, not user:password@host")
    if is_loopback_host(host) and not local_ok:
        raise WebhookError("on a shared server, a localhost webhook needs a host:port allowlist entry")
    if not is_loopback_host(host) and not resolves(host):
        raise WebhookError(f"webhook host {host} does not resolve")
    if not is_loopback_host(host) and is_private_host(host) and not host_allowlisted(host, allowlist, port):
        raise WebhookError("webhook host resolves to a private address; add it to the allowlist first")
    if len(url) > 500:
        raise WebhookError("webhook URL too long")
    return url


def build_message(summary: RunSummary, link: str | None) -> str:
    g = summary.gate
    gate = "PASSED" if g and g.passed else ("COULD NOT MEASURE" if g and g.error else "FAILED")
    status = "" if summary.status == "completed" else f", run {summary.status.replace('_', ' ')}"
    lines = [f"AX Launchpad — {summary.suite}: Agent Journey Score {summary.readiness} (gate {gate}{status})"]
    cmp = summary.comparison or {}
    if cmp.get("cells") and cmp.get("drop") is not None:
        lines.append(f"Change vs run #{cmp['previous_run_id']}: {-cmp['drop']:+.1f} "
                     f"(over the {cmp['cells']} scenario/agent cells both runs measured)")
    for r in summary.regressions[:5]:
        lines.append(f"Regression: {r.scenario_id} on {r.agent}: {r.previous:.0%} -> {r.current:.0%}")
    if summary.gate and not summary.gate.passed:
        lines += [f"- {r}" for r in summary.gate.reasons[:5]]
    if link:
        lines.append(link)
    return "\n".join(lines)


def send_schedule_skipped_alert(schedule_id: int, reason: str) -> None:
    """A scheduled run that never starts (budget, verification, kill switch) is silent unless we say so."""
    with session() as s:
        sched = s.get(Schedule, schedule_id)
        if not sched or not sched.alert_webhook:
            return
        url, name = sched.alert_webhook, f"schedule #{schedule_id}"
    _post_in_background(url, f"AX Launchpad — {name} did not start: {reason[:300]}", "schedule", schedule_id)


def send_run_alerts(run_id: int, summary: RunSummary) -> None:
    with session() as s:
        run = s.get(Run, run_id)
        if not run or not run.schedule_id:
            return
        sched = s.get(Schedule, run.schedule_id)
        if not sched or not sched.alert_webhook:
            return
        url, alert_on = sched.alert_webhook, sched.alert_on
    broken = summary.status != "completed" or bool(summary.gate and summary.gate.error)
    should = (alert_on == "always"
              or broken  # errors, nothing ran, cancelled: always worth knowing, whatever the rule
              or (alert_on == "gate_fail" and summary.gate is not None and not summary.gate.passed)
              or (alert_on == "regression" and bool(summary.regressions)))
    if not should:
        return
    base = get_config().server.public_url
    link = f"{base.rstrip('/')}/#/runs/{run_id}" if base else None
    _post_in_background(url, build_message(summary, link), "run", run_id)


def _post(url: str, text: str, kind: str, ref: int) -> None:
    try:
        validate_webhook(url)
        httpx.post(url, json={"text": text}, timeout=10, follow_redirects=False)
        audit("scheduler", "alert.sent", kind, ref)
    except Exception as e:  # noqa: BLE001
        audit("scheduler", "alert.failed", kind, ref, error=str(e)[:300])


def _post_in_background(url: str, text: str, kind: str, ref: int) -> None:
    """Webhook calls (DNS + up to 10 s of HTTP) never run on the caller's thread: the scheduler and workers
    call this from the server's event loop. Not a daemon thread, so a CLI process waits for delivery."""
    threading.Thread(target=_post, args=(url, text, kind, ref), name="axl-alert", daemon=False).start()
