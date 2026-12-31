# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Claude computer use via the Anthropic Messages API (``computer_toolset_20260801``).

The page viewport is the "display". Screenshots are returned at viewport size when that fits the
model's image limits (1280x800 by default does), so Claude's coordinates map 1:1. A larger viewport
is downscaled before it is sent (the toolsets reject oversized tool_result images rather than
resizing them) and Claude's coordinates are scaled back to the viewport.
A small custom tool, ``go_to_url``, stands in for a browser address bar.

Refusal fallbacks are deliberately NOT enabled: a refusal by the agent under test is a
measurement (the "wouldn't" class), not an error to route around.
"""

from __future__ import annotations

import base64
import math
import re
from io import BytesIO
from typing import Any

from ..browser import PageUnresponsive, well_formed
from ..gateway import provider_available
from ..spec import Scenario
from .base import AgentContext, AgentResult, classify_message, looks_like_refusal
from .computer import ActionError, ComputerExecutor

NAV_TOOL = {
    "name": "go_to_url",
    "description": "Open a URL or a path on the current website in the browser (like typing in the address bar).",
    "input_schema": {
        "type": "object",
        "properties": {"url": {"type": "string", "description": "Absolute URL or path such as /savings"}},
        "required": ["url"],
        "additionalProperties": False,
    },
}
BATCH_FAIL_TEXT = "Not executed: an earlier computer action in this turn failed."
TRUNCATED_TEXT = ("Not executed: your response hit max_tokens before this tool call was complete, so its input may "
                  "be cut short. Send the action again.")
MAX_TRUNCATED_TURNS = 2
# Image limits by model generation: Claude 4.7 and later read images up to 2576 px on the long edge and 4784
# visual tokens (one per 28x28 px tile); earlier models 1568 px and 1568 tokens.
HIGH_RES_LIMITS = (2576, 4784)
STANDARD_LIMITS = (1568, 1568)


def image_limits(model: str) -> tuple[int, int]:
    m = re.search(r"claude-(?:(\d+)(?:-(\d+))?-(?:opus|sonnet|haiku)|(?:opus|sonnet|haiku)-(\d+)(?:-(\d+))?)", model or "")
    if not m:
        return HIGH_RES_LIMITS
    major = int(m.group(1) or m.group(3))
    minor_s = m.group(2) or m.group(4)
    minor = int(minor_s) if minor_s and len(minor_s) <= 2 else 0  # a date suffix is not a minor version
    return STANDARD_LIMITS if (major, minor) < (4, 7) else HIGH_RES_LIMITS


def _fits(w: int, h: int, max_edge: int, max_tokens: int) -> bool:
    return (math.ceil(w / 28) * 28 <= max_edge and math.ceil(h / 28) * 28 <= max_edge
            and math.ceil(w / 28) * math.ceil(h / 28) <= max_tokens)


def resized_size(width: int, height: int, max_edge: int, max_tokens: int) -> tuple[int, int]:
    """The largest size with the same aspect ratio that the model reads without resizing it."""
    if _fits(width, height, max_edge, max_tokens):
        return width, height
    lo, hi = 0.0, 1.0
    for _ in range(40):
        mid = (lo + hi) / 2
        if _fits(max(1, round(width * mid)), max(1, round(height * mid)), max_edge, max_tokens):
            lo = mid
        else:
            hi = mid
    return max(1, round(width * lo)), max(1, round(height * lo))


class ClaudeComputerUse:
    adapter = "claude_cu"
    fidelity = "simulated"
    provider = "anthropic"
    local = False
    batch_fail_text = BATCH_FAIL_TEXT

    def tools(self) -> list[dict[str, Any]]:
        return [{"type": "computer_toolset_20260801"}, NAV_TOOL]

    def __init__(self, name: str, cfg: dict[str, Any]) -> None:
        self.name = name
        self.model = cfg.get("model", "claude-opus-5-5")
        self.effort = cfg.get("effort", "medium")
        self.max_tokens = int(cfg.get("max_tokens", 16000))
        self.model_ref = f"anthropic:{self.model}"

    def available(self) -> tuple[bool, str | None]:
        return provider_available("anthropic")

    def supports(self, scenario: Scenario) -> tuple[bool, str | None]:
        return True, None

    async def run(self, ctx: AgentContext) -> AgentResult:
        import anthropic

        client = anthropic.AsyncAnthropic(timeout=180, max_retries=2)
        ex = ComputerExecutor(ctx)
        self._setup_scale(ex)
        png, _ = await ex.screenshot()
        messages: list[dict[str, Any]] = [{
            "role": "user",
            "content": [{"type": "text", "text": ctx.task_prompt}, self._img(png)],
        }]
        tools = self.tools()
        interactions = 0
        truncated = 0
        task = getattr(ctx.scenario, "task", None)
        while True:
            ctx.check_time()
            ctx.guard.check(self.model_ref, est_input_tokens=6_000, est_output_tokens=2_000)
            try:
                resp = await client.messages.create(
                    model=self.model,
                    max_tokens=self.max_tokens,
                    tools=tools,
                    messages=messages,
                    cache_control={"type": "ephemeral"},
                    thinking={"type": "adaptive", "display": "summarized"},
                    output_config={"effort": self.effort},
                )
            except anthropic.BadRequestError as e:
                return AgentResult("error", error=f"Anthropic rejected the request: {e.message}", model=self.model)
            except anthropic.RateLimitError:
                return AgentResult("error", error="Anthropic rate limit reached after retries", model=self.model)
            except anthropic.APIStatusError as e:
                return AgentResult("error", error=f"Anthropic API error {e.status_code}", model=self.model)
            except anthropic.APIConnectionError:
                return AgentResult("error", error="could not reach the Anthropic API", model=self.model)

            u = resp.usage
            ctx.guard.record(self.model_ref, u.input_tokens, u.output_tokens,
                             cache_read=u.cache_read_input_tokens or 0, cache_write=u.cache_creation_input_tokens or 0)
            messages.append({"role": "assistant", "content": resp.content})

            for b in resp.content:
                if b.type == "thinking" and getattr(b, "thinking", ""):
                    ctx.log.add("agent_message", text=b.thinking, detail={"source": "reasoning summary"})

            if resp.stop_reason == "refusal":
                sd = getattr(resp, "stop_details", None)
                detail = f"{getattr(sd, 'category', None)}: {getattr(sd, 'explanation', '')}" if sd else None
                ctx.log.add("refusal", text=detail or "model declined (stop_reason=refusal)")
                return AgentResult("refused", answer="", model=self.model, refusal_detail=detail)

            tool_uses = [b for b in resp.content if b.type == "tool_use"]
            text = "".join(b.text for b in resp.content if b.type == "text").strip()
            if text:
                ctx.log.add("agent_message", text=text)

            if resp.stop_reason == "max_tokens" and tool_uses:
                # The last tool call may be cut short: never run partial input. Say so and let Claude resend it.
                truncated += 1
                if truncated > MAX_TRUNCATED_TURNS:
                    return AgentResult("failed", answer=text, model=self.model,
                                       error="responses kept hitting max_tokens in the middle of a tool call")
                ctx.log.add("note", action="truncated_tool_call",
                            text=f"{len(tool_uses)} tool call(s) not run: the response hit max_tokens")
                messages.append({"role": "user", "content": [
                    {**self._result_base(tu), "content": TRUNCATED_TEXT, "is_error": True} for tu in tool_uses]})
                continue
            truncated = 0

            if not tool_uses:
                if resp.stop_reason == "max_tokens":
                    return AgentResult("failed", answer=text, model=self.model, error="response hit max_tokens")
                kind = classify_message(text, task)
                if kind != "final" and interactions < 6:
                    interactions += 1
                    reply = await ctx.ask_human(text)
                    messages.append({"role": "user", "content": [{"type": "text", "text": reply}]})
                    continue
                status = "refused" if looks_like_refusal(text) else "completed"
                return AgentResult(status, answer=text, model=self.model)

            results = await self._run_batch(ex, tool_uses)
            messages.append({"role": "user", "content": results})

    @staticmethod
    def _result_base(tu: Any) -> dict[str, Any]:
        base: dict[str, Any] = {"type": "tool_result", "tool_use_id": tu.id}
        toolset = getattr(tu, "toolset_name", None)
        if toolset:
            base["toolset_name"] = toolset
        return base

    async def _run_batch(self, ex: ComputerExecutor, tool_uses: list[Any]) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        failed = False
        for tu in tool_uses:
            toolset = getattr(tu, "toolset_name", None)
            base = self._result_base(tu)
            if failed:
                results.append({**base, "content": self.batch_fail_text, "is_error": True})
                continue
            try:
                content = await self._execute(ex, tu.name, dict(tu.input or {}), toolset)
                results.append({**base, "content": _with_notes(content, ex.s.take_dialog_notes())})
            except (ActionError, ValueError, TypeError, KeyError, PageUnresponsive) as e:
                failed = True
                results.append({**base, "content": _with_notes(f"Error: {well_formed(str(e))[:4000]}",
                                                                ex.s.take_dialog_notes()), "is_error": True})
            except Exception as e:
                if type(e).__name__ in ("Cancelled", "StepLimit"):
                    raise
                failed = True
                results.append({**base, "content": f"Error: {type(e).__name__}: {well_formed(str(e))[:200]}",
                                "is_error": True})
        await self._finish_batch(ex, results)
        return results

    async def _finish_batch(self, ex: ComputerExecutor, results: list[dict[str, Any]]) -> None:
        # Always end the turn with a fresh screenshot so Claude sees the current state.
        last = results[-1]
        if not last.get("is_error") and not _has_image(last.get("content")):
            try:
                png, _ = await ex.screenshot()
            except PageUnresponsive as e:
                last["content"] = _with_notes(last["content"], [f"No screenshot: {e}."])
                return
            c = last["content"]
            last["content"] = ([{"type": "text", "text": c}] if isinstance(c, str) else list(c)) + [self._img(png)]

    # ------------------------------------------------------------------ screenshot scale

    def _setup_scale(self, ex: ComputerExecutor) -> None:
        """Pick the screenshot size the model reads as-is; coordinates scale back to the viewport."""
        w, h = ex.s.viewport
        self._viewport = (w, h)
        self._shot_size = resized_size(w, h, *image_limits(self.model))
        self._sx = w / self._shot_size[0]
        self._sy = h / self._shot_size[1]

    def _img(self, png: bytes) -> dict[str, Any]:
        """A screenshot (or zoom) as an image block, downscaled when it is over the model's image limits
        (a full screenshot always to the same size, so coordinates scale back consistently)."""
        limits = image_limits(self.model)
        try:
            from PIL import Image

            img = Image.open(BytesIO(png))
            if not _fits(img.width, img.height, *limits):
                full = getattr(self, "_shot_size", None)
                target = full if full and (img.width, img.height) == getattr(self, "_viewport", None) else \
                    resized_size(img.width, img.height, *limits)
                buf = BytesIO()
                img.resize(target, Image.LANCZOS).save(buf, format="PNG")
                png = buf.getvalue()
        except Exception:  # noqa: BLE001 - send what we have
            pass
        return _image(png)

    def _to_viewport(self, ex: ComputerExecutor, coord: Any, what: str = "coordinate") -> tuple[int, int]:
        """A model coordinate (screenshot pixels) as a viewport point. Off-screen points are an error, not
        silently moved to the edge."""
        if not isinstance(coord, (list, tuple)) or len(coord) != 2:
            raise ActionError(f"{what} must be [x, y]")
        x, y = float(coord[0]), float(coord[1])
        sw, sh = getattr(self, "_shot_size", ex.s.viewport)
        if not (0 <= x < sw and 0 <= y < sh):
            raise ActionError(f"{what} ({x:g}, {y:g}) is outside the {sw}x{sh} screen")
        w, h = ex.s.viewport
        return min(w - 1, round(x * getattr(self, "_sx", 1.0))), min(h - 1, round(y * getattr(self, "_sy", 1.0)))

    def _region_to_viewport(self, ex: ComputerExecutor, region: Any) -> list[float]:
        if not isinstance(region, list) or len(region) != 4:
            raise ActionError("zoom needs region [x0, y0, x1, y1]")
        sx, sy = getattr(self, "_sx", 1.0), getattr(self, "_sy", 1.0)
        return [float(region[0]) * sx, float(region[1]) * sy, float(region[2]) * sx, float(region[3]) * sy]

    async def _execute(self, ex: ComputerExecutor, name: str, inp: dict[str, Any], toolset: str | None) -> Any:
        if name == "go_to_url" and not toolset:
            return await ex.navigate(str(inp.get("url", "")))
        coord = inp.get("coordinate")
        mods = _mods(inp.get("text")) if name.endswith("click") or name == "scroll" else None
        if name == "screenshot":
            png, _ = await ex.screenshot()
            return [self._img(png)]
        if name == "zoom":
            return [self._img(await ex.zoom(self._region_to_viewport(ex, inp.get("region"))))]
        if name in ("left_click", "right_click", "middle_click", "double_click", "triple_click"):
            x, y = self._to_viewport(ex, coord) if coord is not None else ex.mouse
            button = {"right_click": "right", "middle_click": "middle"}.get(name, "left")
            clicks = {"double_click": 2, "triple_click": 3}.get(name, 1)
            await ex.click(x, y, button=button, clicks=clicks, modifiers=mods)
            return "OK"
        if name == "left_click_drag":
            await ex.drag([self._to_viewport(ex, inp.get("start_coordinate"), "start_coordinate"),
                           self._to_viewport(ex, coord)])
            return "OK"
        if name == "mouse_move":
            await ex.move(*self._to_viewport(ex, coord))
            return "OK"
        if name == "left_mouse_down":
            await ex.mouse_down()
            return "OK"
        if name == "left_mouse_up":
            await ex.mouse_up()
            return "OK"
        if name == "cursor_position":
            sx, sy = getattr(self, "_sx", 1.0), getattr(self, "_sy", 1.0)
            return f"X={round(ex.mouse[0] / sx)},Y={round(ex.mouse[1] / sy)}"
        if name == "scroll":
            direction = inp.get("scroll_direction", "down")
            asked = int(inp.get("scroll_amount", 3))
            amount = max(1, min(asked, 30))
            step = 100 * amount
            dx, dy = {"up": (0, -step), "down": (0, step), "left": (-step, 0), "right": (step, 0)}.get(direction, (0, step))
            x, y = self._to_viewport(ex, coord) if coord is not None else (None, None)
            await ex.scroll(x, y, dx, dy)
            return "OK" if amount == asked else f"Scrolled {amount}, not {asked} (one scroll is 1 to 30)."
        if name == "type":
            await ex.type_text(str(inp.get("text", "")))
            return "OK"
        if name == "key":
            return await ex.key(str(inp.get("text", "")), int(inp.get("repeat", 1))) or "OK"
        if name == "hold_key":
            d, note = await ex.hold_key(str(inp.get("text", "")), float(inp.get("duration", 1)))
            return f"Held {inp.get('text', '')} for {d:g}s{note}." if note else "OK"
        if name == "wait":
            d, note = await ex.wait(float(inp.get("duration", 1)))
            return f"Waited {d:g}s{note}." if note else "OK"
        raise ActionError(f"unsupported action {name}")


def _mods(text: Any) -> list[str] | None:
    if not text or not isinstance(text, str):
        return None
    return [p for p in text.split("+") if p]


def _image(png: bytes) -> dict[str, Any]:
    return {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                         "data": base64.b64encode(png).decode()}}


def _with_notes(content: Any, notes: list[str]) -> Any:
    """Append notes (e.g. "A confirm dialog ... was dismissed.") to a tool result's content."""
    if not notes:
        return content
    text = "\n".join(notes)
    if isinstance(content, str):
        return f"{content}\n{text}" if content else text
    return [*list(content or []), {"type": "text", "text": text}]


def _has_image(content: Any) -> bool:
    return isinstance(content, list) and any(isinstance(c, dict) and c.get("type") == "image" for c in content)
