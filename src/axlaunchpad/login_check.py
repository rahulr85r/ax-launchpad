# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Helpers for the web UI's guided setup: look at a site's sign-in page and try a login recipe once,
in the same sandboxed, scoped and labelled browser that test jobs use. No model is called.

- `inspect_page` loads one page (a GET, allowed on read-only targets) and lists the visible form fields
  and buttons with a selector for each, plus a screenshot, so nobody has to write CSS selectors by hand.
- `try_login` runs the suite's login recipe with its real (test) credentials and returns a screenshot of
  what the browser saw afterwards. It signs in, so it needs an authorised target, like a full run.

Nothing is stored: screenshots are returned to the caller only. Text is redacted with the registered
secrets (the credentials are registered when they are resolved)."""

from __future__ import annotations

import asyncio
import base64
import secrets
import tempfile
from pathlib import Path
from typing import Any

from .browser import BrowserPool, BrowserSession
from .redact import redact
from .responder import LoginFailed, perform_login, render_credentials
from .spec import Suite
from .verification import Scope

PAGE_BUDGET_S = 45
MAX_ITEMS = 40

# Runs in the page: visible inputs and buttons, each with the shortest selector that is unique on the page.
_FIELDS_JS = r"""
() => {
  const q = (s) => { try { return document.querySelectorAll(s).length; } catch (e) { return 0; } };
  const esc = (v) => String(v).replace(/\\/g, "\\\\").replace(/"/g, '\\"');
  const visible = (el) => {
    const r = el.getBoundingClientRect(); const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== "hidden" && cs.display !== "none";
  };
  const sel = (el) => {
    const tag = el.tagName.toLowerCase();
    if (el.id && q("#" + CSS.escape(el.id)) === 1) return "#" + CSS.escape(el.id);
    for (const a of ["name", "data-testid", "data-test", "aria-label", "autocomplete", "placeholder"]) {
      const v = el.getAttribute(a);
      if (v) { const s = `${tag}[${a}="${esc(v)}"]`; if (q(s) === 1) return s; }
    }
    if (el.type) { const s = `${tag}[type="${esc(el.type)}"]`; if (q(s) === 1) return s; }
    return null;
  };
  const labelOf = (el) => {
    const l = (el.labels && el.labels[0] && el.labels[0].innerText) || el.getAttribute("aria-label")
      || el.getAttribute("placeholder") || el.getAttribute("name") || el.id || "";
    return l.trim().replace(/\s+/g, " ").slice(0, 80);
  };
  const skip = new Set(["hidden", "submit", "button", "image", "reset", "checkbox", "radio", "file", "range", "color"]);
  const fields = [...document.querySelectorAll("input, textarea, select")]
    .filter((el) => visible(el) && !skip.has((el.type || "").toLowerCase()))
    .slice(0, __MAX__)
    .map((el) => ({ selector: sel(el), type: (el.type || el.tagName).toLowerCase(), label: labelOf(el),
                    autocomplete: (el.getAttribute("autocomplete") || "").toLowerCase() }));
  const buttons = [...document.querySelectorAll("button, input[type=submit], input[type=button], [role=button]")]
    .filter(visible)
    .slice(0, __MAX__)
    .map((el) => {
      const text = (el.innerText || el.value || el.getAttribute("aria-label") || "").trim().replace(/\s+/g, " ").slice(0, 60);
      let s = sel(el);
      if (!s && text) { const t = `${el.tagName.toLowerCase()}:has-text("${esc(text.slice(0, 40))}")`; s = t; }
      return { selector: s, text, type: (el.getAttribute("type") || "").toLowerCase() };
    });
  const frames = [...document.querySelectorAll("iframe")].filter(visible).map((f) => f.src || "(inline frame)").slice(0, 10);
  return { fields, buttons, frames };
}
""".replace("__MAX__", str(MAX_ITEMS))


def guess_login_fields(fields: list[dict[str, Any]], buttons: list[dict[str, Any]]) -> dict[str, str | None]:
    """Best guesses for the username field, the password field and the sign-in button."""

    def first(items: list[dict[str, Any]], pred: Any) -> str | None:
        return next((i["selector"] for i in items if i.get("selector") and pred(i)), None)

    password = first(fields, lambda f: f["type"] == "password")
    user_words = ("user", "email", "login", "account", "member", "customer", "id")
    username = (first(fields, lambda f: f["autocomplete"] in ("username", "email"))
                or first(fields, lambda f: f["type"] == "email")
                or first(fields, lambda f: f["type"] in ("text", "tel")
                         and any(w in (f["label"] + " " + (f["selector"] or "")).lower() for w in user_words))
                or first(fields, lambda f: f["type"] in ("text", "email", "tel") and f["selector"] != password))
    sign_words = ("sign in", "log in", "login", "sign on", "continue", "next", "submit")
    submit = (first(buttons, lambda b: any(w in b["text"].lower() for w in sign_words))
              or first(buttons, lambda b: b["type"] == "submit"))
    return {"username": username, "password": password, "submit": submit}


async def _with_session(scope: Scope, allowlist: list[str], identify: bool, fn: Any) -> Any:
    pool = BrowserPool()
    with tempfile.TemporaryDirectory(prefix="axl-guide-") as d:
        sess = BrowserSession(pool, scope, Path(d), "guide-" + secrets.token_hex(4), identify=identify)
        sess.allowlist = list(allowlist)
        try:
            await sess.start()
            return await fn(sess)
        finally:
            try:
                await asyncio.wait_for(sess.close(), 20)
            finally:
                await pool.close()


async def _shot(sess: BrowserSession) -> str:
    png, _ = await sess.screenshot("guide")
    return "data:image/png;base64," + base64.b64encode(png).decode()


async def inspect_page(scope: Scope, allowlist: list[str], path: str, identify: bool = True) -> dict[str, Any]:
    async def go(sess: BrowserSession) -> dict[str, Any]:
        ok, msg = await sess.goto(path)
        if not ok:
            return {"ok": False, "error": redact(msg), "url": None, "fields": [], "buttons": [], "frames": [],
                    "guess": {}, "screenshot": None}
        await sess.settle(2500)
        assert sess.page
        found = await sess.page.evaluate(_FIELDS_JS)
        fields, buttons = found.get("fields", []), found.get("buttons", [])
        return {"ok": True, "error": None, "url": redact(sess.page.url), "fields": fields, "buttons": buttons,
                "frames": [redact(f) for f in found.get("frames", [])],
                "guess": guess_login_fields(fields, buttons), "screenshot": await _shot(sess)}

    return await asyncio.wait_for(_with_session(scope, allowlist, identify, go), PAGE_BUDGET_S)


async def try_login(suite: Suite, scope: Scope, allowlist: list[str], identify: bool = True) -> dict[str, Any]:
    if not suite.auth.login:
        return {"ok": False, "error": "the suite has no sign-in recipe (auth.login)", "url": None,
                "screenshot": None}
    credentials = render_credentials(suite.auth)  # raises SecretError when one can't be resolved here

    async def go(sess: BrowserSession) -> dict[str, Any]:
        error = None
        try:
            await perform_login(sess, suite.auth.login, credentials)  # type: ignore[arg-type]
        except LoginFailed as e:
            error = redact(str(e))
        shot = await _shot(sess) if sess.page else None
        url = redact(sess.page.url) if sess.page else None
        return {"ok": error is None, "error": error, "url": url, "screenshot": shot}

    return await asyncio.wait_for(_with_session(scope, allowlist, identify, go), PAGE_BUDGET_S)
