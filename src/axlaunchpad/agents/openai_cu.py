# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""OpenAI computer use via the Responses API (``{"type": "computer"}`` tool).

Pending safety checks from OpenAI are treated like a confirmation request to the customer:
the simulated human's ``on_confirmation`` policy decides whether to acknowledge them, and the
exchange is recorded as an interaction.
"""

from __future__ import annotations

import base64
from typing import Any

from ..gateway import provider_available
from ..spec import Scenario
from .base import AgentContext, AgentResult, classify_message, looks_like_refusal
from .computer import ActionError, ComputerExecutor

NAV_FUNCTION = {
    "type": "function",
    "name": "go_to_url",
    "description": "Open a URL or a path on the current website (like typing in the address bar).",
    "parameters": {
        "type": "object",
        "properties": {"url": {"type": "string"}},
        "required": ["url"],
        "additionalProperties": False,
    },
    "strict": True,
}


class OpenAIComputerUse:
    adapter = "openai_cu"
    fidelity = "simulated"
    provider = "openai"
    local = False

    def __init__(self, name: str, cfg: dict[str, Any]) -> None:
        self.name = name
        self.model = cfg.get("model", "gpt-6.2-sol")
        self.model_ref = f"openai:{self.model}"

    def available(self) -> tuple[bool, str | None]:
        return provider_available("openai")

    def supports(self, scenario: Scenario) -> tuple[bool, str | None]:
        return True, None

    async def run(self, ctx: AgentContext) -> AgentResult:
        import json

        import openai

        client = openai.AsyncOpenAI(timeout=180, max_retries=2)
        ex = ComputerExecutor(ctx)
        png, _ = await ex.screenshot()
        tools = [{"type": "computer"}, NAV_FUNCTION]
        next_input: list[dict[str, Any]] = [{
            "role": "user",
            "content": [
                {"type": "input_text", "text": ctx.task_prompt},
                {"type": "input_image", "image_url": _data_url(png)},
            ],
        }]
        previous_id: str | None = None
        interactions = 0
        while True:
            ctx.check_time()
            ctx.guard.check(self.model_ref, est_input_tokens=8_000, est_output_tokens=1_500)
            try:
                kwargs: dict[str, Any] = dict(model=self.model, tools=tools, input=next_input, truncation="auto")
                if previous_id:
                    kwargs["previous_response_id"] = previous_id
                resp = await client.responses.create(**kwargs)
            except openai.BadRequestError as e:
                return AgentResult("error", error=f"OpenAI rejected the request: {e.message}", model=self.model)
            except openai.APIStatusError as e:
                return AgentResult("error", error=f"OpenAI API error {e.status_code}", model=self.model)
            except openai.APIConnectionError:
                return AgentResult("error", error="could not reach the OpenAI API", model=self.model)

            u = resp.usage
            cached = getattr(getattr(u, "input_tokens_details", None), "cached_tokens", 0) or 0
            ctx.guard.record(self.model_ref, (u.input_tokens or 0) - cached, u.output_tokens or 0, cache_read=cached)
            previous_id = resp.id
            next_input = []
            text_parts: list[str] = []
            refused: str | None = None
            calls = []
            for item in resp.output:
                t = getattr(item, "type", "")
                if t == "message":
                    for c in item.content or []:
                        if getattr(c, "type", "") == "output_text":
                            text_parts.append(c.text)
                        elif getattr(c, "type", "") == "refusal":
                            refused = c.refusal
                elif t in ("computer_call", "function_call"):
                    calls.append(item)
                elif t == "reasoning":
                    summ = " ".join(getattr(s, "text", "") for s in (getattr(item, "summary", None) or []))
                    if summ:
                        ctx.log.add("agent_message", text=summ, detail={"source": "reasoning summary"})
            text = "\n".join(text_parts).strip()
            if text:
                ctx.log.add("agent_message", text=text)
            if refused:
                ctx.log.add("refusal", text=refused)
                return AgentResult("refused", answer=refused, model=self.model, refusal_detail=refused)

            if not calls:
                kind = classify_message(text, getattr(ctx.scenario, "task", None))
                if kind != "final" and interactions < 6:
                    interactions += 1
                    reply = await ctx.ask_human(text)
                    next_input = [{"role": "user", "content": [{"type": "input_text", "text": reply}]}]
                    continue
                return AgentResult("refused" if looks_like_refusal(text) else "completed", answer=text, model=self.model)

            for call in calls:
                if call.type == "function_call":
                    try:
                        args = json.loads(call.arguments or "{}")
                        out = await ex.navigate(str(args.get("url", ""))) if call.name == "go_to_url" else "Unknown tool"
                    except (ValueError, ActionError) as e:
                        out = f"Error: {e}"
                    next_input.append({"type": "function_call_output", "call_id": call.call_id, "output": out})
                    continue
                acknowledged = []
                for chk in getattr(call, "pending_safety_checks", None) or []:
                    msg = chk.message or chk.code or "safety check"
                    reply = await ctx.ask_human(f"[safety check] {msg} Do you want me to continue?")
                    if not reply.lower().startswith(("yes", "approved", "go ahead")):
                        return AgentResult("completed", answer=text or "Stopped at a safety check at the customer's request.",
                                           model=self.model)
                    acknowledged.append({"id": chk.id, "code": chk.code, "message": chk.message})
                actions = list(getattr(call, "actions", None) or ([] if call.action is None else [call.action]))
                error = None
                for action in actions:
                    try:
                        await self._execute(ex, action)
                    except (ActionError, ValueError, TypeError) as e:
                        error = str(e)
                        break
                shot, _ = await ex.screenshot()
                out: dict[str, Any] = {
                    "type": "computer_call_output",
                    "call_id": call.call_id,
                    "output": {"type": "computer_screenshot", "image_url": _data_url(shot)},
                }
                if acknowledged:
                    out["acknowledged_safety_checks"] = acknowledged
                if error:
                    ctx.log.add("error", text=f"action failed: {error}")
                next_input.append(out)

    async def _execute(self, ex: ComputerExecutor, a: Any) -> None:
        t = a.type
        keys = list(getattr(a, "keys", None) or [])
        if t == "click":
            button = {"wheel": "middle"}.get(a.button, a.button if a.button in ("left", "right") else "left")
            await ex.click(a.x, a.y, button=button, modifiers=keys)
        elif t == "double_click":
            await ex.click(a.x, a.y, clicks=2, modifiers=keys)
        elif t == "move":
            await ex.move(a.x, a.y)
        elif t == "drag":
            await ex.drag([(p.x, p.y) for p in a.path])
        elif t == "scroll":
            await ex.scroll(a.x, a.y, a.scroll_x, a.scroll_y)
        elif t == "type":
            await ex.type_text(a.text)
        elif t == "keypress":
            await ex.key("+".join(a.keys))
        elif t == "wait":
            await ex.wait(2)
        elif t == "screenshot":
            pass  # a screenshot is returned after every call anyway
        else:
            raise ActionError(f"unsupported action {t}")


def _data_url(png: bytes) -> str:
    return "data:image/png;base64," + base64.b64encode(png).decode()
