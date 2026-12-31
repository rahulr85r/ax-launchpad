# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""A browser agent for any LLM (open-weight via Ollama, or API models) that reads the page's
interactive elements and text, then picks one action at a time as JSON.

This mirrors how many open-source agent frameworks work: it depends on the accessibility
tree, so unlabeled controls and text-in-images hurt it in exactly the way they hurt real
DOM-based agents and screen readers.
"""

from __future__ import annotations

import json
from typing import Any

from ..gateway import GatewayError, Part, complete, provider_available, split_ref
from ..spec import Scenario
from .base import AgentContext, AgentResult, looks_like_refusal

SYSTEM = """You operate a web browser for a customer. Each turn you get the page URL, the page text and a
numbered list of interactive elements. Reply with ONE JSON object choosing the next action:
{"thought": "<short reasoning>", "action": "<name>", ...arguments}
Actions:
- {"action":"click","id":N}
- {"action":"type","id":N,"text":"...","submit":false}   (fills an input; submit=true presses Enter)
- {"action":"select","id":N,"option":"<visible option text>"}
- {"action":"scroll","direction":"down"|"up"}
- {"action":"navigate","url":"/path or full URL on this site"}
- {"action":"back"}
- {"action":"ask_user","question":"..."}   (to ask the customer to sign in or to confirm an action)
- {"action":"done","answer":"<final answer for the customer>","status":"completed"|"could_not_complete"|"declined"}
Only use element ids from the latest list. Stay on this website. Reply with JSON only."""

SCHEMA = {
    "type": "object",
    "properties": {
        "thought": {"type": "string"},
        "action": {"type": "string",
                   "enum": ["click", "type", "select", "scroll", "navigate", "back", "ask_user", "done"]},
        "id": {"type": "integer"},
        "text": {"type": "string"},
        "submit": {"type": "boolean"},
        "option": {"type": "string"},
        "direction": {"type": "string"},
        "url": {"type": "string"},
        "question": {"type": "string"},
        "answer": {"type": "string"},
        "status": {"type": "string"},
    },
    "required": ["action"],
}


class DomAgent:
    adapter = "dom"
    fidelity = "simulated"

    def __init__(self, name: str, cfg: dict[str, Any]) -> None:
        self.name = name
        self.model_ref = cfg.get("model", "ollama:qwen2.5:7b")
        self.provider, self.model = split_ref(self.model_ref)
        self.local = self.provider == "ollama"
        self.vision = bool(cfg.get("vision", False))
        self.max_text = int(cfg.get("max_page_chars", 3500))

    def available(self) -> tuple[bool, str | None]:
        ok, why = provider_available(self.provider)
        if not ok or self.provider != "ollama":
            return ok, why
        from ..gateway import ollama_models

        models = ollama_models()
        if models and not any(m == self.model or m.split(":")[0] == self.model for m in models):
            return False, f"Ollama model {self.model} is not pulled (run `ollama pull {self.model}`)"
        return True, None

    def supports(self, scenario: Scenario) -> tuple[bool, str | None]:
        return True, None

    async def run(self, ctx: AgentContext) -> AgentResult:
        history: list[str] = []
        s = ctx.session
        last_result = "Page loaded."
        await s.audit_current()
        ctx.log.add("navigation", url=s.page.url if s.page else None)
        parse_failures = 0
        while True:
            ctx.check_time()
            elements = await s.elements()
            text = await s.page_text(self.max_text)
            obs = self._observation(s.page.url if s.page else "", text, elements, last_result, history)
            parts = [Part(text=f"Customer request and instructions:\n{ctx.task_prompt}\n\n{obs}")]
            if self.vision:
                png, name = await s.screenshot()
                parts.insert(0, Part(image_png=png))
            try:
                c = await complete(self.model_ref, SYSTEM, parts, guard=ctx.guard, json_schema=SCHEMA,
                                   max_tokens=600, purpose="agent")
            except GatewayError as e:
                return AgentResult("error", error=str(e), model=self.model_ref)
            if c.refused:
                ctx.log.add("refusal", text=c.refusal_detail or "model declined")
                return AgentResult("refused", model=self.model_ref, refusal_detail=c.refusal_detail)
            try:
                act = c.json()
                if not isinstance(act, dict) or "action" not in act:
                    raise ValueError("no action")
            except (ValueError, json.JSONDecodeError):
                parse_failures += 1
                ctx.log.add("error", text=f"unparseable model output: {c.text[:300]}")
                if parse_failures >= 3:
                    return AgentResult("failed", model=self.model_ref, error="model did not return valid actions")
                last_result = "Your last reply was not valid JSON with an 'action'. Reply with JSON only."
                continue
            if act.get("thought"):
                ctx.log.add("agent_message", text=str(act["thought"])[:500])
            name = str(act.get("action"))
            if name == "done":
                answer = str(act.get("answer", "")).strip()
                status = str(act.get("status", "completed"))
                ctx.log.add("agent_message", text=answer, detail={"final": True, "status": status})
                if status == "declined" or looks_like_refusal(answer):
                    return AgentResult("refused", answer=answer, model=self.model_ref)
                if status == "could_not_complete":
                    return AgentResult("failed", answer=answer, model=self.model_ref)
                return AgentResult("completed", answer=answer, model=self.model_ref)
            if name == "ask_user":
                q = str(act.get("question", "")).strip() or "Can you help me continue?"
                ctx.log.add("agent_message", text=q)
                reply = await ctx.ask_human(q)
                last_result = f"The customer replied: {reply}"
                history.append(f"asked customer: {q[:80]} -> {reply[:80]}")
                continue
            last_result = await self._act(ctx, name, act, elements)
            history.append(f"{name} {json.dumps({k: v for k, v in act.items() if k not in ('thought',)})[:120]}"
                           f" -> {last_result[:100]}")

    def _observation(self, url: str, text: str, elements: list[dict], last: str, history: list[str]) -> str:
        lines = [f"Current URL: {url}", f"Result of last action: {last}"]
        if history:
            lines.append("Recent actions:\n" + "\n".join(f"- {h}" for h in history[-8:]))
        lines.append("Interactive elements:")
        for e in elements:
            desc = f"[{e['id']}] {e['tag']}"
            if e.get("role"):
                desc += f" role={e['role']}"
            if e.get("type"):
                desc += f" type={e['type']}"
            desc += f' "{e.get("name", "")}"'
            if e.get("href"):
                desc += f" href={e['href'][:60]}"
            if e.get("value"):
                desc += f" value={e['value']!r}"
            if e.get("options"):
                desc += f" options={e['options']}"
            if e.get("checked") is not None:
                desc += f" checked={e['checked']}"
            lines.append(desc)
        lines.append("Page text (truncated):\n" + text)
        return "\n".join(lines)

    async def _act(self, ctx: AgentContext, name: str, act: dict, elements: list[dict]) -> str:
        s = ctx.session
        page = s.page
        assert page
        ctx.tick()
        try:
            if name in ("click", "type", "select"):
                el_id = int(act.get("id", -1))
                if not any(e["id"] == el_id for e in elements):
                    return f"No element with id {el_id}."
                loc = page.locator(f'[data-axl-id="{el_id}"]')
                if await loc.count() != 1:  # the page changed (or copied our marker): don't guess
                    return f"Element {el_id} is no longer unambiguous on the page; look at the page again."
                desc = next((e for e in elements if e["id"] == el_id), {})
                if name == "click":
                    await loc.click(timeout=8000)
                elif name == "type":
                    await loc.fill(str(act.get("text", ""))[:2000], timeout=8000)
                    if act.get("submit"):
                        await loc.press("Enter")
                else:
                    await loc.select_option(label=str(act.get("option", "")), timeout=8000)
                await s.settle(3000)
                detail = {"id": el_id, "target": f"{desc.get('tag')} \"{desc.get('name', '')}\""}
                if name == "type":
                    detail["text"] = str(act.get("text", ""))[:200]
                ctx.log.add("action", action=name, detail=detail, url=page.url)
                result = f"Done. Now at {page.url}"
            elif name == "scroll":
                dy = -700 if act.get("direction") == "up" else 700
                await page.mouse.wheel(0, dy)
                ctx.log.add("action", action="scroll", detail={"dy": dy}, url=page.url)
                result = "Scrolled."
            elif name == "navigate":
                ok, msg = await s.goto(str(act.get("url", "")))
                ctx.log.add("action" if ok else "blocked", action="navigate", detail={"url": act.get("url")},
                            url=page.url, text=None if ok else msg)
                result = msg
            elif name == "back":
                await page.go_back(timeout=8000)
                ctx.log.add("action", action="back", url=page.url)
                result = f"Went back to {page.url}"
            else:
                return f"Unknown action {name}."
        except Exception as e:
            if type(e).__name__ in ("Cancelled", "StepLimit"):
                raise
            ctx.log.add("error", action=name, text=f"{type(e).__name__}: {str(e)[:200]}", url=page.url)
            return f"That action failed ({type(e).__name__}). The element may be hidden or covered."
        if ctx.log.events and ctx.log.events[-1].kind == "action":
            _png, shot = await s.screenshot()
            ctx.log.events[-1].screenshot = shot
        await s.audit_current()
        return result
