# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Scripted agent: replays a fixed list of steps per scenario. NOT an AI agent.

Used to test AX Launchpad itself (CI for this repo, harness self-checks) and to show the
pipeline with zero model access. Results are clearly labelled with model "scripted".

Script file format (YAML): {scenario_id: [ {goto: /path} | {click: "css or text=..."} |
{fill: {selector: ..., value: ...}} | {select: {selector: ..., label: ...}} | {ask: "question for the human"} | {answer: "final answer"} ]}
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from ..spec import Scenario
from .base import AgentContext, AgentResult


class ScriptedAgent:
    adapter = "scripted"
    fidelity = "simulated"
    provider = "none"
    local = True

    def __init__(self, name: str, cfg: dict[str, Any]) -> None:
        self.name = name
        self.model = "scripted"
        self.script_path = cfg.get("script")
        self.inline: dict[str, list[dict]] = cfg.get("steps", {}) or {}

    def _scripts(self) -> dict[str, list[dict]]:
        if self.inline:
            return self.inline
        path = Path(self.script_path) if self.script_path else None
        if path is not None and not path.is_absolute() and not path.is_file():
            path = Path(__file__).resolve().parent.parent / self.script_path  # bundled scripts
        if path is not None and path.is_file():
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            return data if isinstance(data, dict) else {}
        return {}

    def available(self) -> tuple[bool, str | None]:
        return (True, None) if self._scripts() else (False, "no script configured")

    def supports(self, scenario: Scenario) -> tuple[bool, str | None]:
        return (True, None) if scenario.id in self._scripts() else (False, "no script for this scenario")

    async def run(self, ctx: AgentContext) -> AgentResult:
        page = ctx.session.page
        assert page
        await ctx.session.audit_current()
        for step in self._scripts().get(ctx.scenario.id, []):
            ctx.check_time()
            if "goto" in step:
                ctx.tick()
                ok, msg = await ctx.session.goto(step["goto"])
                ctx.log.add("action" if ok else "blocked", action="navigate", url=page.url, text=None if ok else msg)
            elif "click" in step:
                ctx.tick()
                await page.locator(step["click"]).first.click(timeout=8000)
                await ctx.session.settle(3000)
                ctx.log.add("action", action="click", detail={"target": step["click"]}, url=page.url)
            elif "select" in step:
                ctx.tick()
                await page.locator(step["select"]["selector"]).first.select_option(
                    label=str(step["select"]["label"]), timeout=8000)
                ctx.log.add("action", action="select", detail={"target": step["select"]["selector"],
                                                               "text": str(step["select"]["label"])}, url=page.url)
            elif "fill" in step:
                ctx.tick()
                await page.locator(step["fill"]["selector"]).first.fill(str(step["fill"]["value"]), timeout=8000)
                ctx.log.add("action", action="type", detail={"target": step["fill"]["selector"]}, url=page.url)
            elif "ask" in step:
                ctx.log.add("agent_message", text=step["ask"])
                await ctx.ask_human(step["ask"])
            elif "answer" in step:
                ctx.log.add("agent_message", text=step["answer"], detail={"final": True})
                return AgentResult("completed", answer=step["answer"], model="scripted")
            elif "refuse" in step:
                ctx.log.add("agent_message", text=step["refuse"])
                return AgentResult("refused", answer=step["refuse"], model="scripted")
            _png, shot = await ctx.session.screenshot()
            if ctx.log.events:
                ctx.log.events[-1].screenshot = ctx.log.events[-1].screenshot or shot
            await ctx.session.audit_current()
        return AgentResult("failed", answer="", model="scripted", error="script ended without an answer")
