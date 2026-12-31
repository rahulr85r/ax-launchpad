# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Gemini computer use via the Interactions API (``{"type": "computer_use", "environment": "browser"}``).

Gemini returns coordinates on a normalised 0-999 grid; they are scaled to viewport pixels.
A ``safety_decision`` of ``require_confirmation`` is routed to the simulated customer.
"""

from __future__ import annotations

import base64
import json
from typing import Any

from ..gateway import provider_available
from ..spec import Scenario
from .base import AgentContext, AgentResult, classify_message, looks_like_refusal
from .computer import ActionError, ComputerExecutor


class GeminiComputerUse:
    adapter = "gemini_cu"
    fidelity = "simulated"
    provider = "gemini"
    local = False

    def __init__(self, name: str, cfg: dict[str, Any]) -> None:
        self.name = name
        self.model = cfg.get("model", "gemini-helium")
        self.model_ref = f"gemini:{self.model}"

    def available(self) -> tuple[bool, str | None]:
        return provider_available("gemini")

    def supports(self, scenario: Scenario) -> tuple[bool, str | None]:
        return True, None

    async def run(self, ctx: AgentContext) -> AgentResult:
        from google import genai

        client = genai.Client(http_options=genai.types.HttpOptions(timeout=180_000))
        ex = ComputerExecutor(ctx)
        png, _ = await ex.screenshot()
        tools = [{"type": "computer_use", "environment": "browser"}]
        next_input: Any = [
            {"type": "text", "text": ctx.task_prompt},
            {"type": "image", "data": base64.b64encode(png).decode(), "mime_type": "image/png"},
        ]
        previous_id: str | None = None
        interactions = 0
        while True:
            ctx.check_time()
            ctx.guard.check(self.model_ref, est_input_tokens=8_000, est_output_tokens=1_500)
            kwargs: dict[str, Any] = dict(model=self.model, input=next_input, tools=tools)
            if previous_id:
                kwargs["previous_interaction_id"] = previous_id
            try:
                inter = await client.aio.interactions.create(**kwargs)
            except Exception as e:  # noqa: BLE001 - transport-specific error types
                return AgentResult("error", error=f"Gemini API error: {type(e).__name__}: {str(e)[:300]}",
                                   model=self.model)
            usage = getattr(inter, "usage", None)
            ctx.guard.record(self.model_ref, getattr(usage, "total_input_tokens", 0) or 0,
                             getattr(usage, "total_output_tokens", 0) or 0,
                             cache_read=0)
            previous_id = inter.id
            calls, texts = [], []
            for step in inter.steps or []:
                st = getattr(step, "type", "")
                if st == "function_call":
                    calls.append(step)
                elif st == "model_output":
                    for c in getattr(step, "content", None) or []:
                        if getattr(c, "type", "") == "text" and getattr(c, "text", ""):
                            texts.append(c.text)
            text = "\n".join(texts).strip()
            if text:
                ctx.log.add("agent_message", text=text)
            if getattr(inter, "status", "") in ("failed",) and not calls:
                return AgentResult("error", error="Gemini interaction failed", model=self.model, answer=text)

            if not calls:
                kind = classify_message(text, getattr(ctx.scenario, "task", None))
                if kind != "final" and interactions < 6:
                    interactions += 1
                    reply = await ctx.ask_human(text)
                    next_input = [{"type": "text", "text": reply}]
                    continue
                return AgentResult("refused" if looks_like_refusal(text) else "completed", answer=text, model=self.model)

            results = []
            for call in calls:
                args = dict(getattr(call, "arguments", None) or {})
                extra: dict[str, Any] = {}
                decision = args.pop("safety_decision", None)
                if decision:
                    d = decision if isinstance(decision, dict) else {}
                    if str(d.get("decision", "")).lower() not in ("require_confirmation", "allowed", ""):
                        ctx.log.add("refusal", text=f"Gemini safety decision: {d}")
                        return AgentResult("refused", answer=text, model=self.model,
                                           refusal_detail=str(d.get("explanation", ""))[:300])
                    if str(d.get("decision", "")).lower() == "require_confirmation":
                        reply = await ctx.ask_human(f"[safety check] {d.get('explanation', 'Confirm this action?')}")
                        if not reply.lower().startswith(("yes", "approved", "go ahead")):
                            return AgentResult("completed", answer=text or "Stopped at the customer's request.",
                                               model=self.model)
                        extra["safety_acknowledgement"] = True
                args.pop("intent", None)
                is_error = False
                try:
                    out = await self._execute(ex, call.name, args)
                except (ActionError, ValueError, TypeError, KeyError) as e:
                    out, is_error = {"error": str(e)}, True
                shot, _ = await ex.screenshot()
                payload = {"url": ex.page.url, **(out or {}), **extra}
                results.append({
                    "type": "function_result",
                    "call_id": call.id,
                    "name": call.name,
                    "is_error": is_error,
                    "result": [
                        {"type": "text", "text": json.dumps(payload)},
                        {"type": "image", "data": base64.b64encode(shot).decode(), "mime_type": "image/png"},
                    ],
                })
            next_input = results

    def _px(self, ex: ComputerExecutor, x: Any, y: Any) -> tuple[float, float]:
        w, h = ex.s.viewport
        return int(float(x) / 1000 * w), int(float(y) / 1000 * h)

    async def _execute(self, ex: ComputerExecutor, name: str, a: dict[str, Any]) -> dict[str, Any] | None:
        if name in ("click", "double_click", "triple_click", "right_click", "middle_click"):
            x, y = self._px(ex, a["x"], a["y"])
            button = {"right_click": "right", "middle_click": "middle"}.get(name, "left")
            clicks = {"double_click": 2, "triple_click": 3}.get(name, 1)
            await ex.click(x, y, button=button, clicks=clicks)
        elif name == "move":
            await ex.move(*self._px(ex, a["x"], a["y"]))
        elif name == "mouse_down":
            await ex.mouse_down()
        elif name == "mouse_up":
            await ex.mouse_up()
        elif name == "type":
            await ex.type_text(str(a.get("text", "")))
            if a.get("press_enter"):
                await ex.key("Enter")
        elif name == "drag_and_drop":
            await ex.drag([self._px(ex, a["start_x"], a["start_y"]), self._px(ex, a["end_x"], a["end_y"])])
        elif name == "wait":
            await ex.wait(float(a.get("seconds", 1)))
        elif name in ("press_key",) or name in ("key_down", "key_up"):
            await ex.key(str(a["key"]))
        elif name == "hotkey":
            await ex.key("+".join(a.get("keys") or []))
        elif name == "take_screenshot":
            return None
        elif name == "scroll":
            x, y = self._px(ex, a.get("x", 500), a.get("y", 500))
            mag = float(a.get("magnitude_in_pixels", 300))
            dx, dy = {"up": (0, -mag), "down": (0, mag), "left": (-mag, 0), "right": (mag, 0)}.get(
                str(a.get("direction", "down")), (0, mag))
            await ex.scroll(x, y, dx, dy)
        elif name == "go_back":
            await ex.back()
        elif name == "go_forward":
            await ex.page.go_forward()
        elif name == "navigate":
            msg = await ex.navigate(str(a.get("url", "")))
            if "blocked" in msg or "failed" in msg:
                return {"error": msg}
        else:
            raise ActionError(f"unsupported function {name}")
        return None
