# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Vendor agent toolsets executed in our browser: member dispatch, scope and evidence (no model calls)."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import pytest


@pytest.fixture
def allow_cdp(monkeypatch):
    """CDP agents are off unless the admin opts in (allow_cdp_agents); these tests opt in."""
    monkeypatch.setattr("axlaunchpad.browser.cdp_agents_allowed", lambda: True)


def _ctx(sess, tmp_path):
    from axlaunchpad.agents.base import AgentContext, EventLog
    from axlaunchpad.budget import BudgetGuard

    async def ask(_):
        return "ok"

    return AgentContext(session=sess, scenario=None, task_prompt="", start_url=sess.scope.origin + "/", max_steps=60,
                        deadline=time.monotonic() + 120, guard=BudgetGuard(None, None, 0), log=EventLog(),
                        ask_human=ask, is_cancelled=lambda: False)


def _tu(name, i, **inp):
    return SimpleNamespace(id=f"toolu_{i}", name=name, input=inp, toolset_name="browser")


def test_claude_browser_members_run_in_our_session(axl_env, demobank, tmp_path):
    from axlaunchpad.agents.claude_browser import ClaudeBrowserUse
    from axlaunchpad.agents.computer import ComputerExecutor
    from axlaunchpad.browser import BrowserPool, BrowserSession
    from axlaunchpad.verification import Scope

    async def go():
        pool = BrowserPool()
        sess = BrowserSession(pool, Scope(origin=demobank), tmp_path, "run-test")
        await sess.start()
        await sess.goto("/")
        agent = ClaudeBrowserUse("claude-browser", {})
        agent._state_url = agent._state_title = ""
        ex = ComputerExecutor(_ctx(sess, tmp_path))
        try:
            # Tools entry: one toolset, no name, tab management and scripting switched off.
            [entry] = agent.tools()
            assert entry["type"] == "browser_toolset_20260801" and "name" not in entry
            assert entry["configs"]["javascript_exec"] == {"enabled": False}
            assert entry["configs"]["new_tab"] == {"enabled": False}

            tree = await agent._execute(ex, "read_page", {"filter": "interactive"}, "browser")
            assert "[ref_1]" in tree and 'link "' in tree

            found = await agent._execute(ex, "find", {"query": "savings link"}, "browser")
            ref = found.splitlines()[0].rsplit("[", 1)[1].rstrip("]")
            # Refs stay stable across reads until navigation.
            again = await agent._execute(ex, "read_page", {"filter": "interactive"}, "browser")
            assert f"[{ref}]" in again

            # A batch: click the ref, then read text. Results echo toolset_name; state block reported once.
            results = await agent._run_batch(ex, [_tu("left_click", 1, target={"type": "ref", "ref": ref}),
                                                  _tu("get_page_text", 2)])
            assert [r["toolset_name"] for r in results] == ["browser", "browser"]
            assert not any(r.get("is_error") for r in results)
            assert "savings" in sess.page.url.lower()
            assert any(isinstance(b, dict) and b.get("type") == "browser_state"
                       for b in results[-1]["content"])

            # Scope: the API doesn't filter URLs, so navigate must. Later calls in the batch are halted.
            results = await agent._run_batch(ex, [_tu("navigate", 3, url="https://example.com/"),
                                                  _tu("screenshot", 4)])
            assert results[0]["is_error"] and "outside the test scope" in results[0]["content"]
            assert results[1] == {"type": "tool_result", "tool_use_id": "toolu_4", "toolset_name": "browser",
                                  "content": "Not executed: an earlier action in this turn failed.", "is_error": True}
            assert any("example.com" in b.url for b in sess.ev.blocked)
            for bad in ("javascript:alert(1)", "file:///etc/passwd", "chrome://settings"):
                r = await agent._run_batch(ex, [_tu("navigate", 5, url=bad)])
                assert r[0]["is_error"], bad

            # Disabled members, unknown tabs and stale refs get specific errors, never a crash.
            r = await agent._run_batch(ex, [_tu("javascript_exec", 6, text="1+1")])
            assert r[0]["is_error"] and "isn't available" in r[0]["content"]
            r = await agent._run_batch(ex, [_tu("screenshot", 7, tab_id="tab-9")])
            assert r[0]["is_error"] and "tab-9" in r[0]["content"]
            await agent._execute(ex, "navigate", {"url": "/"}, "browser")
            r = await agent._run_batch(ex, [_tu("left_click", 8, target={"type": "ref", "ref": "ref_99999"})])
            assert r[0]["is_error"] and "stale" in r[0]["content"]

            # list_tabs answers with exactly one browser_state block for our single tab.
            [state] = await agent._execute(ex, "list_tabs", {}, "browser")
            assert state["type"] == "browser_state" and state["tabs"][0]["tab_id"] == "tab-1"
            assert state["tabs"][0]["active"] is True

            # Evidence: actions are logged with screenshots, like every other agent.
            assert any(e.kind in ("action", "navigation") and e.screenshot for e in ex.ctx.log.events)
        finally:
            await sess.close()
            await pool.close()

    asyncio.run(go())


def test_claude_browser_form_input_and_coordinates(axl_env, demobank, tmp_path):
    from axlaunchpad.agents.claude_browser import ClaudeBrowserUse
    from axlaunchpad.agents.computer import ComputerExecutor
    from axlaunchpad.browser import BrowserPool, BrowserSession
    from axlaunchpad.verification import Scope

    async def go():
        pool = BrowserPool()
        sess = BrowserSession(pool, Scope(origin=demobank), tmp_path, "run-test")
        await sess.start()
        await sess.goto("/login")
        agent = ClaudeBrowserUse("claude-browser", {})
        agent._state_url = agent._state_title = ""
        ex = ComputerExecutor(_ctx(sess, tmp_path))
        try:
            tree = await agent._execute(ex, "read_page", {"filter": "interactive"}, "browser")
            box = next((ln for ln in tree.splitlines() if ln.startswith(("textbox", "searchbox", "combobox"))), None)
            if box is None:
                pytest.fail("login page has no text field")
            ref = box.rsplit("[", 1)[1].rstrip("]")
            msg = await agent._execute(ex, "form_input", {"target": {"type": "ref", "ref": ref}, "value": "10001"},
                                       "browser")
            assert ref in msg
            with pytest.raises(Exception, match="outside"):
                await agent._execute(ex, "left_click", {"target": {"type": "coordinate", "x": 5000, "y": 5}}, "browser")
        finally:
            await sess.close()
            await pool.close()

    asyncio.run(go())


def test_cdp_session_keeps_scope_for_an_attached_sdk(axl_env, demobank, tmp_path, allow_cdp):
    """A vendor SDK attaching over CDP (as Nova Act does: connect_over_cdp, contexts[0], then the
    existing page or a new one) must still be inside our scope rules and identification."""
    from playwright.async_api import async_playwright

    from axlaunchpad import RUN_HEADER
    from axlaunchpad.browser import BrowserPool, BrowserSession
    from axlaunchpad.verification import Scope

    async def go():
        pool = BrowserPool()
        sess = BrowserSession(pool, Scope(origin=demobank), tmp_path, "run-cdp", cdp=True, ua_token="VendorAgent")
        await sess.start()
        assert sess.cdp_endpoint and sess.cdp_endpoint.startswith("ws://127.0.0.1:")
        seen = []
        sess.context.on("request", lambda r: seen.append((r.url, r.headers.get(RUN_HEADER.lower()),
                                                          r.headers.get("user-agent", ""))))
        async with async_playwright() as pw:
            other = await pw.chromium.connect_over_cdp(sess.cdp_endpoint)
            ctx = other.contexts[0]
            page = ctx.pages[-1]                      # cdp_use_existing_page=True
            await page.goto(demobank + "/savings")
            assert "savings" in page.url
            try:
                await page.goto("https://example.com/", timeout=10_000)
            except Exception:
                pass
            assert "example.com" not in page.url
            fresh = await ctx.new_page()              # cdp_use_existing_page=False
            try:
                await fresh.goto("https://example.com/", timeout=10_000)
            except Exception:
                pass
            assert "example.com" not in fresh.url
            await other.close()
        blocked = [b.url for b in sess.ev.blocked]
        assert sum("example.com" in u for u in blocked) >= 2
        doc = next(s for s in seen if s[0].endswith("/savings"))
        assert doc[1] == "run-cdp" and "VendorAgent" in doc[2] and "AXLaunchpad/" in doc[2]
        profile = sess._profile_dir
        await sess.close()
        await pool.close()
        import os
        assert profile and not os.path.exists(profile)

    asyncio.run(go())


def _fake_nova_act(monkeypatch, calls):
    """A stand-in for the nova-act SDK with the same attach path as its source (connect_over_cdp,
    contexts[0], existing page when cdp_use_existing_page) and its error/result types."""
    import enum
    import sys
    import types

    from playwright.async_api import async_playwright

    class GuardrailDecision(enum.Enum):
        PASS = "pass"
        BLOCK = "block"

    errs = types.ModuleType("nova_act.types.act_errors")
    class ActError(Exception): ...
    for name, base in [("ActError", Exception), ("ActAgentError", "ActError"), ("ActTimeoutError", "ActError"),
                       ("ActExceededMaxStepsError", "ActAgentError"), ("ActAgentFailed", "ActAgentError"),
                       ("ActExecutionError", "ActError"), ("ActStateGuardrailError", "ActExecutionError"),
                       ("ActAPIError", "ActError"), ("ActClientError", "ActAPIError"),
                       ("ActGuardrailsError", "ActClientError"), ("ActRateLimitExceededError", "ActClientError"),
                       ("ActServerError", "ActAPIError")]:
        setattr(errs, name, type(name, (getattr(errs, base) if isinstance(base, str) else base,), {}))

    class NovaAct:
        def __init__(self, **kw):
            calls.append(kw)
            self.kw = kw

        async def __aenter__(self):
            self._pw = await async_playwright().start()
            self._browser = await self._pw.chromium.connect_over_cdp(self.kw["cdp_endpoint_url"])
            ctx = self._browser.contexts[0]
            self.page = ctx.pages[-1] if self.kw.get("cdp_use_existing_page") else await ctx.new_page()
            await self.page.goto(self.kw["starting_page"])
            return self

        async def __aexit__(self, *a):
            await self._browser.close()
            await self._pw.stop()

        async def act_get(self, prompt, max_steps=None, timeout=None):
            calls.append({"prompt": prompt, "max_steps": max_steps})
            guard = self.kw["state_guardrail"]
            # The agent tries to wander off-site first: the guardrail says BLOCK, the route also blocks.
            assert guard(types.SimpleNamespace(browser_url="https://example.com/")) == GuardrailDecision.BLOCK
            try:
                await self.page.goto("https://example.com/", timeout=10_000)
            except Exception:
                pass
            await asyncio.sleep(0.3)  # let Chromium finish showing its error page for the blocked load
            await self.page.goto(self.kw["starting_page"].rstrip("/") + "/savings")
            text = await self.page.inner_text("body")
            rate = next(w for w in text.split() if w.endswith("%"))
            return types.SimpleNamespace(response=f"The savings rate is {rate}.",
                                         metadata=types.SimpleNamespace(num_steps_executed=3))

    pkg = types.ModuleType("nova_act")
    pkg.GuardrailDecision = GuardrailDecision
    aio = types.ModuleType("nova_act.asyncio")
    aio.NovaAct = NovaAct
    tys = types.ModuleType("nova_act.types")
    tys.act_errors = errs
    for name, mod in [("nova_act", pkg), ("nova_act.asyncio", aio), ("nova_act.types", tys),
                      ("nova_act.types.act_errors", errs)]:
        monkeypatch.setitem(sys.modules, name, mod)


def test_nova_act_adapter_drives_our_cdp_session(axl_env, demobank, tmp_path, monkeypatch, allow_cdp):
    from axlaunchpad.agents import build_agent
    from axlaunchpad.browser import BrowserPool, BrowserSession
    from axlaunchpad.verification import Scope

    calls: list = []
    _fake_nova_act(monkeypatch, calls)
    agent = build_agent("nova-act")
    monkeypatch.delenv("NOVA_ACT_API_KEY", raising=False)
    ok, why = agent.available()
    assert not ok and "NOVA_ACT_API_KEY" in why
    assert agent.needs_cdp and agent.ua_token == "NovaAct" and agent.external_billing

    async def go():
        pool = BrowserPool()
        sess = BrowserSession(pool, Scope(origin=demobank), tmp_path, "run-nova", cdp=True, ua_token=agent.ua_token,
                              viewport=agent.viewport)
        await sess.start()
        ctx = _ctx(sess, tmp_path)
        ctx.scenario = type("S", (), {"task": "What is the savings rate?"})()
        try:
            res = await agent.run(ctx)
        finally:
            await sess.close()
            await pool.close()
        return res, sess, ctx

    res, sess, ctx = asyncio.run(go())
    assert res.status == "completed" and "%" in res.answer
    init = calls[0]
    assert init["cdp_use_existing_page"] is True and init["headless"] is True
    assert "user_agent" not in init  # our context sets the UA (with NovaAct + our token), not the SDK
    assert (init["screen_width"], init["screen_height"]) == (1600, 900)
    assert any("example.com" in b.url for b in sess.ev.blocked)  # route blocked it too, not just the guardrail
    assert any(e.kind == "blocked" for e in ctx.log.events)
    assert ctx.steps == 3


def test_nova_act_unavailable_in_local_only(axl_env, monkeypatch, allow_cdp):
    from axlaunchpad.agents import build_agent
    from axlaunchpad.db import set_setting

    monkeypatch.setenv("NOVA_ACT_API_KEY", "x")
    set_setting("data_mode", "local_only")
    ok, why = build_agent("nova-act").available()
    assert not ok and "local_only" in why
