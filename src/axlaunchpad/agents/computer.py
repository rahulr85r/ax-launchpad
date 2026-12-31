# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Shared executor for screenshot/coordinate ("computer use") agents on a Playwright page."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from ..browser import JS_TEXT, BrowserSession, to_playwright_key, well_formed
from .base import AgentContext, Cancelled

MAX_KEY_REPEAT = 100   # the toolsets' own limit for `repeat`
MAX_KEY_PRESSES = 200  # presses one key action may make in all (a sequence times its repeat)
MAX_WAIT_S = 30.0      # the toolsets' limit for wait / hold_key durations


class ActionError(Exception):
    pass


class ComputerExecutor:
    """Executes mouse/keyboard actions in page-viewport pixel space and logs them."""

    def __init__(self, ctx: AgentContext) -> None:
        self.ctx = ctx
        self.s: BrowserSession = ctx.session
        self.mouse = (0, 0)
        self._last_url = ""

    @property
    def page(self):
        assert self.s.page
        return self.s.page

    def _clamp(self, x: float, y: float) -> tuple[int, int]:
        w, h = self.s.viewport
        return max(0, min(round(x), w - 1)), max(0, min(round(y), h - 1))

    async def _after(self, action: str, detail: dict[str, Any]) -> None:
        await asyncio.sleep(0.25)
        await self.s.settle(2500)
        url = self.page.url
        self.ctx.log.add("action", action=action, detail=detail, url=url)
        if url != self._last_url:
            self._last_url = url
            self.ctx.log.add("navigation", url=url)
            await self.s.audit_current()

    async def click(self, x: float, y: float, button: str = "left", clicks: int = 1,
                    modifiers: list[str] | None = None) -> None:
        self.ctx.tick()
        px, py = self._clamp(x, y)
        mods = [to_playwright_key(m) for m in (modifiers or [])]
        for m in mods:
            await self.page.keyboard.down(m)
        try:
            await self.page.mouse.click(px, py, button=button, click_count=clicks)
        finally:
            for m in reversed(mods):
                await self.page.keyboard.up(m)
        self.mouse = (px, py)
        await self._after("click" if clicks == 1 else f"click x{clicks}",
                          {"x": px, "y": py, "button": button, "target": await self._describe(px, py)})

    async def _describe(self, x: int, y: int) -> str:
        try:
            return well_formed(await self.s.evaluate(
                """([x,y]) => {""" + JS_TEXT + """ const el = document.elementFromPoint(x,y); if (!el) return '';
                const t = String(el.getAttribute('aria-label') || el.innerText || el.value || el.alt || '').trim();
                return el.tagName.toLowerCase() + (t ? ' "' + cut(t, 60) + '"' : ''); }""",
                [x, y], "element at point", 5.0,
            ) or "")
        except Exception:  # noqa: BLE001
            return ""

    def _remaining(self) -> float:
        return max(0.0, self.ctx.deadline - time.monotonic() - 1.0)

    async def _sleep(self, seconds: float) -> None:
        """Sleep in short slices so a cancelled run stops promptly."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            if self.ctx.is_cancelled():
                raise Cancelled("run cancelled or kill switch engaged")
            await asyncio.sleep(min(left, 0.5))

    async def move(self, x: float, y: float) -> None:
        px, py = self._clamp(x, y)
        await self.page.mouse.move(px, py)
        self.mouse = (px, py)

    async def drag(self, path: list[tuple[float, float]]) -> None:
        self.ctx.tick()
        if len(path) < 2:
            raise ActionError("drag needs at least two points")
        sx, sy = self._clamp(*path[0])
        await self.page.mouse.move(sx, sy)
        await self.page.mouse.down()
        for x, y in path[1:]:
            px, py = self._clamp(x, y)
            await self.page.mouse.move(px, py, steps=5)
        await self.page.mouse.up()
        await self._after("drag", {"from": path[0], "to": path[-1]})

    async def mouse_down(self) -> None:
        await self.page.mouse.down()

    async def mouse_up(self) -> None:
        await self.page.mouse.up()

    async def scroll(self, x: float | None, y: float | None, dx: float, dy: float) -> None:
        self.ctx.tick()
        if x is not None and y is not None:
            await self.move(x, y)
        await self.page.mouse.wheel(dx, dy)
        await self._after("scroll", {"dx": dx, "dy": dy})

    async def type_text(self, text: str) -> None:
        self.ctx.tick()
        if len(text) > 5000:
            raise ActionError("text too long")
        await self.page.keyboard.type(text, delay=8)
        await self._after("type", {"text": text})

    async def key(self, combo: str, repeat: int = 1) -> str:
        """Press a key or combination; space-separated combos are pressed in order, and `repeat` repeats the
        whole sequence. Returns a note for the model when a limit cut it short (empty otherwise)."""
        self.ctx.tick()
        seq = [to_playwright_key(c) for c in str(combo).split()] or [to_playwright_key(str(combo))]
        asked = max(1, int(repeat))
        times = min(asked, MAX_KEY_REPEAT, max(1, MAX_KEY_PRESSES // len(seq)))
        for _ in range(times):
            for k in seq:
                await self.page.keyboard.press(k)
        await self._after("key", {"key": combo, "repeat": times})
        if times < asked:
            return f"Repeated {times} times, not {asked}: one key action presses at most {MAX_KEY_PRESSES} keys " \
                   f"(repeat at most {MAX_KEY_REPEAT})."
        return ""

    def _duration(self, seconds: float) -> tuple[float, str]:
        asked = max(0.0, float(seconds))
        d = min(asked, MAX_WAIT_S, self._remaining())
        note = ""
        if d < asked:
            why = f"the limit is {MAX_WAIT_S:.0f}s" if asked > MAX_WAIT_S and d >= MAX_WAIT_S - 0.01 \
                else "the scenario's time limit is close"
            note = f" (not {asked:g}s: {why})"
        return round(d, 1), note

    async def hold_key(self, combo: str, seconds: float) -> tuple[float, str]:
        """Hold a key down. Returns (seconds held, note when the duration was limited)."""
        self.ctx.tick()
        d, note = self._duration(seconds)
        k = to_playwright_key(combo)
        await self.page.keyboard.down(k)
        try:
            await self._sleep(d)
        finally:
            await self.page.keyboard.up(k)
        await self._after("hold_key", {"key": combo, "seconds": d})
        return d, note

    async def wait(self, seconds: float) -> tuple[float, str]:
        """Wait. Returns (seconds waited, note when the duration was limited)."""
        self.ctx.check_time()
        d, note = self._duration(seconds)
        await self._sleep(d)
        await self._after("wait", {"seconds": d})
        return d, note

    async def navigate(self, url: str) -> str:
        self.ctx.tick()
        ok, msg = await self.s.goto(url)
        if not ok:
            self.ctx.log.add("blocked", action="navigate", text=msg, url=url)
            return msg
        await self._after("navigate", {"url": url})
        return msg

    async def back(self) -> str:
        self.ctx.tick()
        try:
            await self.page.go_back(timeout=10_000)
        except Exception:  # noqa: BLE001
            pass
        await self._after("back", {})
        return f"Now at {self.page.url}"

    async def screenshot(self) -> tuple[bytes, str]:
        png, name = await self.s.screenshot()
        if self.ctx.log.events:
            last = self.ctx.log.events[-1]
            if last.screenshot is None and last.kind in ("action", "navigation"):
                last.screenshot = name
                return png, name
        self.ctx.log.add("note", action="screenshot", screenshot=name, url=self.page.url)
        return png, name

    async def zoom(self, region: list[float]) -> bytes:
        """Capture a region and scale it to the viewport size (Claude toolset `zoom`)."""
        x0, y0 = self._clamp(region[0], region[1])
        x1, y1 = self._clamp(region[2], region[3])
        if x1 <= x0 or y1 <= y0:
            raise ActionError("zoom region must have positive width and height")
        png = await self.s.bounded(self.page.screenshot(type="png", clip={"x": x0, "y": y0, "width": x1 - x0,
                                                                          "height": y1 - y0}, timeout=10_000),
                                   "zoom screenshot", 12.0)
        try:
            from io import BytesIO

            from PIL import Image  # optional

            img = Image.open(BytesIO(png))
            w, h = self.s.viewport
            scale = min(w / img.width, h / img.height)
            img = img.resize((max(1, int(img.width * scale)), max(1, int(img.height * scale))))
            buf = BytesIO()
            img.save(buf, format="PNG")
            return buf.getvalue()
        except ImportError:
            return png
