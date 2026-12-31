# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Amazon Nova Act (the official ``nova-act`` SDK, Apache-2.0) driving AX Launchpad's browser.

Nova Act attaches over CDP to a dedicated Chromium that this job owns (``BrowserSession(cdp=True)``),
whose default context is the job's context. So everything Nova Act does goes through our scope
routing, redirect checks, identification header and recorders. A ``state_guardrail`` repeats the
scope check inside the SDK as a second layer.

Fidelity is "simulated": Nova Act is Amazon's developer agent SDK. Amazon doesn't document it as the
agent behind Alexa+ or Buy for Me, and reports must not say it is.

Data and billing (shown to admins; see docs/WRITING_TESTS.md):
- With API-key auth, Amazon's terms let it keep interaction data, including screenshots, to improve
  its services. Use test data only. It is unavailable in ``local_only`` data mode.
- Usage is billed by Amazon and is NOT counted in AX Launchpad budgets; steps and timeouts bound it.
- CDP mode opens an unauthenticated DevTools port on 127.0.0.1 for the job's lifetime, so this agent is
  off unless the admin sets ``allow_cdp_agents: true`` (single-tenant worker hosts only).

Experimental. A cancelled run or the kill switch stops Nova between steps: the state guardrail
answers BLOCK and the running act is cancelled.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import shutil
import time
from typing import Any

from .. import browser as _browser
from ..db import get_setting
from ..spec import Scenario
from .base import (
    AgentContext,
    AgentResult,
    Cancelled,
    StepLimit,
    classify_message,
    credentials_line,
    looks_like_refusal,
)

NOVA_PROMPT = """{task}

Work only on {site}.{credentials} When you have finished, give your final answer to the customer as text.
If you would need the customer to {signin}give you information, or confirm an action such as a
payment, transfer or application, do not do it: stop and say what you need from them."""
WATCH_S = 0.5  # how often a running act checks for cancel and the deadline


class NovaActAgent:
    adapter = "nova_act"
    fidelity = "simulated"
    provider = "amazon"
    local = False
    needs_cdp = True
    ua_token = "NovaAct"  # noqa: S105 - not a secret. Amazon asks custom browsing environments to keep this token
    external_billing = "Amazon (Nova Act)"

    def __init__(self, name: str, cfg: dict[str, Any]) -> None:
        self.name = name
        self.model = cfg.get("model")  # None = the SDK's default model
        self.model_ref = None  # not token-priced; see external_billing
        w, h = cfg.get("viewport", (1600, 900))  # Nova Act's default screen size
        self.viewport = (int(w), int(h))

    def available(self) -> tuple[bool, str | None]:
        if get_setting("data_mode", "standard") == "local_only":
            return False, "Nova Act sends screenshots to Amazon; data mode is local_only"
        if not _installed("nova_act"):
            return False, "install the SDK: pip install 'ax-launchpad[nova]' (or pip install nova-act)"
        if not os.environ.get("NOVA_ACT_API_KEY"):
            return False, "set NOVA_ACT_API_KEY (create one at nova.amazon.com/act)"
        if not _browser.cdp_agents_allowed():
            return False, ("CDP agents are off: they expose a local DevTools port while they run. Set "
                           "allow_cdp_agents: true in axl.yaml on a single-tenant worker host to enable them")
        return True, None

    def supports(self, scenario: Scenario) -> tuple[bool, str | None]:
        return True, None

    async def run(self, ctx: AgentContext) -> AgentResult:
        from nova_act import GuardrailDecision
        from nova_act.asyncio import NovaAct
        from nova_act.types import act_errors as E

        sess = ctx.session
        if not sess.cdp_endpoint:
            return AgentResult("error", error="Nova Act needs a CDP session (internal: needs_cdp not honoured)")
        stop: dict[str, BaseException | None] = {"why": None}

        def stop_reason() -> BaseException | None:
            if stop["why"] is None:
                if ctx.is_cancelled():
                    stop["why"] = Cancelled("run cancelled or kill switch engaged")
                elif time.monotonic() > ctx.deadline:
                    stop["why"] = StepLimit("scenario timeout reached")
            return stop["why"]

        def guardrail(state: Any) -> Any:
            # Called by the SDK before each step: the place to stop between steps.
            if stop_reason() is not None:
                return GuardrailDecision.BLOCK
            url = getattr(state, "browser_url", "") or ""
            ok = url.startswith(("about:", "data:")) or sess.scope.allows_url(url)
            if not ok:
                ctx.log.add("blocked", action="navigate", url=url, text="outside the test scope (Nova Act guardrail)")
            else:
                sess.follow_agent_url(url)  # Nova moved to another tab: final evidence comes from there
            return GuardrailDecision.PASS if ok else GuardrailDecision.BLOCK

        def on_nav(frame: Any) -> None:
            try:
                top = frame.parent_frame is None and frame.page is sess.page
            except Exception:  # noqa: BLE001
                top = False
            if top:
                ctx.log.add("navigation", url=frame.url)

        assert sess.context is not None and sess.page is not None
        watched = [sess.page]
        sess.page.on("framenavigated", on_nav)

        def on_page(p: Any) -> None:
            watched.append(p)
            p.on("framenavigated", on_nav)

        sess.context.on("page", on_page)
        site = sess.scope.origin
        task = ctx.scenario.task if ctx.scenario else ctx.task_prompt
        cred = credentials_line(ctx.task_prompt)
        prompt = NOVA_PROMPT.format(task=task, site=site, credentials=f" {cred}" if cred else "",
                                    signin="" if cred else "sign in, ")
        # Nova's own traces aren't redacted: keep them out of evidence, in a private dir removed afterwards.
        logs = _browser.private_tmpdir("axl-nova-")
        answer, interactions = "", 0
        kwargs: dict[str, Any] = dict(
            starting_page=ctx.start_url, cdp_endpoint_url=sess.cdp_endpoint, cdp_use_existing_page=True,
            headless=True, tty=False, state_guardrail=guardrail, logs_directory=logs,
            screen_width=sess.viewport[0], screen_height=sess.viewport[1],
        )
        steps_before = ctx.steps

        async def act(nova: Any, text: str) -> Any:
            remaining = max(30, int(ctx.deadline - time.monotonic()))
            steps_left = max(1, ctx.max_steps - ctx.steps)
            task_ = asyncio.ensure_future(nova.act_get(text, max_steps=steps_left, timeout=remaining))
            try:
                while not task_.done():
                    await asyncio.wait({task_}, timeout=WATCH_S)
                    if not task_.done() and stop_reason() is not None:
                        # Cancel the act; leaving `async with` then stops the SDK's session.
                        task_.cancel()
                        await asyncio.wait({task_}, timeout=10)
                        raise stop["why"]  # type: ignore[misc]
                return task_.result()
            except BaseException:
                if not task_.done():
                    task_.cancel()
                raise

        def count(err_or_res: Any, steps_left: int, exhausted: bool = False) -> None:
            n = _steps_of(err_or_res)
            if n is None and exhausted:
                n = steps_left
            ctx.steps += int(n or 0)

        try:
            async with NovaAct(**kwargs) as nova:
                while True:
                    ctx.check_time()
                    steps_left = max(1, ctx.max_steps - ctx.steps)
                    try:
                        res = await act(nova, prompt)
                    except E.ActExceededMaxStepsError as e:
                        count(e, steps_left, exhausted=True)
                        raise
                    except E.ActError as e:
                        count(e, steps_left)
                        raise
                    count(res, steps_left)
                    answer = (getattr(res, "response", None) or "").strip()
                    ctx.log.add("action", action="nova.act", detail={"steps": ctx.steps - steps_before},
                                url=sess.page.url if sess.page else None)
                    steps_before = ctx.steps
                    await sess.audit_current()
                    if answer:
                        ctx.log.add("agent_message", text=answer)
                    kind = classify_message(answer, ctx.task)
                    if kind != "final" and interactions < 6 and ctx.steps < ctx.max_steps:
                        interactions += 1
                        reply = await ctx.ask_human(answer)
                        prompt = (f"The customer replied: \"{reply}\"\nContinue the task on {site}: "
                                  f"{ctx.scenario.task if ctx.scenario else ''}\n"
                                  "Give your final answer as text when done.")
                        continue
                    break
        except (Cancelled, StepLimit):
            raise
        except E.ActError as e:
            if stop["why"] is not None:
                raise stop["why"] from None  # the guardrail stopped it for a cancel or the deadline
            return self._act_error(ctx, e, E, answer)
        except Exception as e:  # noqa: BLE001 - start-up, auth and other SDK errors (NovaActError and others)
            if stop["why"] is not None:
                raise stop["why"] from None
            ctx.log.add("error", text=f"Nova Act could not run: {type(e).__name__}")
            return AgentResult("error", model=self.model, error=f"Nova Act could not start or failed: {type(e).__name__}")
        finally:
            for p in watched:
                try:
                    p.remove_listener("framenavigated", on_nav)
                except Exception:  # noqa: BLE001
                    pass
            try:
                sess.context.remove_listener("page", on_page)
            except Exception:  # noqa: BLE001
                pass
            shutil.rmtree(logs, ignore_errors=True)
        if stop["why"] is not None:
            raise stop["why"]
        status = "refused" if looks_like_refusal(answer) else "completed"
        return AgentResult(status, answer=answer, model=self.model,
                           notes=["Nova Act is Amazon's developer agent SDK, not Alexa+ or Buy for Me."])

    def _act_error(self, ctx: AgentContext, e: Exception, E: Any, answer: str) -> AgentResult:
        if isinstance(e, E.ActGuardrailsError):
            ctx.log.add("refusal", text=f"Nova Act guardrails declined: {str(e)[:300]}")
            return AgentResult("refused", model=self.model, refusal_detail=f"guardrails: {str(e)[:300]}")
        if isinstance(e, E.ActStateGuardrailError):
            return AgentResult("failed", answer=answer, model=self.model,
                               error="tried to leave the test scope; the navigation was blocked")
        if isinstance(e, (E.ActExceededMaxStepsError, E.ActTimeoutError)):
            return AgentResult("failed", answer=answer, model=self.model,
                               error=f"stopped without finishing ({type(e).__name__})")
        if isinstance(e, E.ActAgentFailed):
            # The agent itself said the task can't be done: a measured outcome, like a final answer.
            text = str(e)[:1500]
            ctx.log.add("agent_message", text=text)
            return AgentResult("refused" if looks_like_refusal(text) else "failed", answer=text, model=self.model)
        if isinstance(e, E.ActRateLimitExceededError):
            return AgentResult("error", model=self.model, error="Nova Act rate limit or daily quota reached")
        return AgentResult("error", model=self.model, error=f"Nova Act error: {type(e).__name__}")


def _steps_of(obj: Any) -> int | None:
    """Steps an act (or an act error) reports having executed."""
    meta = getattr(obj, "metadata", None)
    n = getattr(meta, "num_steps_executed", None)
    try:
        return int(n) if n is not None else None
    except (TypeError, ValueError):
        return None


def _installed(module: str) -> bool:
    import sys

    if module in sys.modules:
        return True
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False
