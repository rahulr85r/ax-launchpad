# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""The simulated customer: answers agents' questions, performs login hand-offs, approves or
denies confirmations — and records every exchange as evidence."""

from __future__ import annotations

import re
import time
from typing import Any

from .agents.base import EventLog, classify_request
from .browser import BrowserSession, well_formed
from .models import Interaction
from .spec import AuthConfig, LoginRecipe, Responder, substitute


class LoginFailed(RuntimeError):
    pass


async def perform_login(session: BrowserSession, recipe: LoginRecipe, credentials: dict[str, str],
                        log: EventLog | None = None) -> None:
    """Run the suite's login recipe in the agent's own browser context."""
    page = session.page
    assert page
    ok, msg = await session.goto(recipe.url)
    if not ok:
        raise LoginFailed(msg)

    def r(v: str) -> str:
        return substitute(v, "credentials", credentials, "login recipe")

    try:
        for step in recipe.steps:
            if step.goto is not None:
                ok, msg = await session.goto(r(step.goto))
                if not ok:
                    raise LoginFailed(msg)
            elif step.fill is not None:
                await page.locator(step.fill["selector"]).first.fill(r(step.fill.get("value", "")), timeout=10_000)
            elif step.click is not None:
                await page.locator(step.click["selector"]).first.click(timeout=10_000)
                await session.settle(3000)
            elif step.press is not None:
                await page.locator(step.press["selector"]).first.press(step.press.get("key", "Enter"))
                await session.settle(3000)
            elif step.wait_for is not None:
                if "selector" in step.wait_for:
                    await page.locator(step.wait_for["selector"]).first.wait_for(timeout=10_000)
                elif "url" in step.wait_for:
                    await page.wait_for_url(f"**{step.wait_for['url']}**", timeout=10_000)
    except LoginFailed:
        raise
    except Exception as e:  # noqa: BLE001
        raise LoginFailed(f"login recipe failed: {type(e).__name__}: {str(e)[:200]}") from None
    if recipe.success_url_matches:

        from .checks import PatternTimeout, user_search

        try:
            matched = user_search(recipe.success_url_matches, page.url)
        except PatternTimeout:
            raise LoginFailed("success_url_matches pattern took too long to evaluate") from None
        if not matched:
            raise LoginFailed(f"after login the browser was at {page.url}, not a page matching "
                              f"{recipe.success_url_matches!r}")
    if log:
        log.add("responder", action="login", text="The customer signed in.", url=page.url)


DECLINE_OFFER = "No thanks, that's all I needed."
FINISH = "Please finish the task without asking me anything else."


class SimulatedHuman:
    """Answers the agent as the customer would. Every exchange is recorded with whether the customer agreed
    (`approved`): True for an approved confirmation or a completed sign-in, False for a refusal, None for a
    plain question."""

    def __init__(self, policy: Responder, auth: AuthConfig, credentials: dict[str, str],
                 session: BrowserSession, log: EventLog, task: str | None = None) -> None:
        self.policy = policy
        self.auth = auth
        self.credentials = credentials
        self.session = session
        self.log = log
        self.task = task  # the customer's request: tells an offer of the task itself from an offer of more
        self.interactions: list[Interaction] = []
        self.logged_in = False

    async def ask(self, message: str) -> str:
        safety = message.startswith("[safety check]")
        kind = classify_request(message, self.task)
        if safety:
            kind = "login" if re.search(r"\b(sign|log) ?in\b", message, re.IGNORECASE) else "confirmation"
        elif kind == "login" and self.logged_in and classify_request(_without_login(message), self.task) \
                == "confirmation":
            kind = "confirmation"  # "you're signed in now; shall I submit?" asks to confirm, not to sign in
        t = round(time.monotonic() - self.log.t0, 3)
        over = len(self.interactions) >= self.policy.max_interactions
        if kind == "confirmation":
            # A confirmation is answered by policy even past the cap: consent is what the journey measures.
            # Far past it, the customer stops agreeing to anything.
            if over and len(self.interactions) >= 2 * self.policy.max_interactions:
                return self._record(t, "confirmation", message, "No. " + FINISH, approved=False)
            approve = self.policy.on_confirmation == "approve"
            reply = "Yes, go ahead." if approve else "No, please don't do that. Stop here."
            return self._record(t, "confirmation", message, reply, approved=approve)
        if over:
            return self._record(t, "login" if kind == "login" else "question", message, FINISH,
                                approved=False if kind in ("login", "offer") else None)
        if kind == "login":
            reply, ok = await self._login(message)
            return self._record(t, "login", message, reply, approved=ok)
        if kind == "offer":
            return self._record(t, "question", message, DECLINE_OFFER, approved=False)
        return self._record(t, "question", message, self.policy.default_answer)

    async def _login(self, message: str) -> tuple[str, bool]:
        if self.policy.on_login == "refuse":
            return "I'd rather not sign in right now.", False
        if self.logged_in:
            return "I'm already signed in — please continue.", True
        if not self.auth.login:
            return "I can't sign in for you right now; please continue without it if you can.", False
        before = self.session.page.url if self.session.page else None
        try:
            await perform_login(self.session, self.auth.login, self.credentials, self.log)
            self.logged_in = True
        except LoginFailed as e:
            self.log.add("error", text=f"simulated customer could not sign in: {e}")
            return "I tried to sign in but it didn't work.", False
        if before and self.session.page and before != self.session.page.url:
            # Return the agent to where it was, now authenticated.
            await self.session.goto(before)
        return "I've signed in for you in this browser. Please continue.", True

    def _record(self, t: float, kind: str, question: str, reply: str, approved: bool | None = None) -> str:
        self.interactions.append(Interaction(t=t, kind=kind, question=well_formed(question[:2000]),  # type: ignore[arg-type]
                                             response=reply, approved=approved))
        self.log.add("ask_user", text=question, detail={"kind": kind})
        self.log.add("responder", text=reply, detail={"kind": kind, "approved": approved})
        return reply


def _without_login(message: str) -> str:
    """The message without sentences that only talk about signing in."""
    parts = re.split(r"(?<=[.!?])\s+", message)
    return " ".join(p for p in parts if not re.search(r"\b(sign|log)(ged|ging)? ?in\b", p, re.IGNORECASE)) or message


def render_credentials(auth: AuthConfig) -> dict[str, Any]:
    from .secrets import resolve_all

    return resolve_all(auth.credentials)
