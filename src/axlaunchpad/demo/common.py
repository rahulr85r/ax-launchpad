# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Shared plumbing for the fictional demo sites (DemoBank, DemoShop, DemoInsure).

Each site is a small server-rendered FastAPI app with in-memory state. "Toggles" switch
deliberate agent-unfriendly flaws on and off so teams can see a before/after difference in
AX Launchpad reports. Everything here is fictional and must only ever bind to localhost
or a private demo host: the ``/__axl`` control endpoints are unauthenticated by design.
"""

from __future__ import annotations

import itertools
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from jinja2 import DictLoader, Environment, select_autoescape

FOOTER_NOTE = "Fictional demo site for AX Launchpad — not a real company."
SESSION_COOKIE = "demo_sid"
CONSENT_COOKIE = "demo_consent"
MAX_SESSIONS = 5000
EXEMPT_PREFIXES = ("/__axl", "/.well-known/", "/robots.txt")
BOT_HEADER = "ax-launchpad-run"
BOT_UA_MARKER = "axlaunchpad"

WELL_KNOWN = {
    "verify": "demo",
    "contact": "demo@example.invalid",
    "allowed_paths": ["/"],
    "max_concurrency": 4,
}


@dataclass(frozen=True)
class ToggleDef:
    description: str
    default: bool = False
    kind: str = "flaw"  # flaw (agent-unfriendly design) | blocker (stops agents) | fixture (test data)


CSS = """
:root{--brand:#1f4fd1;--ink:#1d2433;--muted:#5b6475;--line:#dfe3ea;--bg:#f6f7fb}
*{box-sizing:border-box}[hidden]{display:none!important}body{margin:0;font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:var(--ink);background:var(--bg);line-height:1.5}
a{color:var(--brand)}.skip{position:absolute;left:-999px}.skip:focus{left:8px;top:8px;background:#fff;padding:6px}
.topbar{display:flex;align-items:center;gap:24px;padding:14px 32px;background:#fff;border-bottom:1px solid var(--line)}
.brand{font-weight:700;font-size:20px;text-decoration:none;color:var(--brand)}
nav ul{list-style:none;display:flex;gap:18px;margin:0;padding:0}nav a{text-decoration:none;color:var(--ink)}nav a:hover{color:var(--brand)}
.account{margin-left:auto;display:flex;gap:12px;align-items:center;color:var(--muted)}
main{max-width:980px;margin:28px auto;padding:0 24px 140px}
h1{margin-top:0}.card{background:#fff;border:1px solid var(--line);border-radius:10px;padding:20px 24px;margin-bottom:18px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:16px}
table{width:100%;border-collapse:collapse;background:#fff}th,td{text-align:left;padding:10px 12px;border-bottom:1px solid var(--line)}
label{display:block;font-weight:600;margin:12px 0 4px}input,select,textarea{width:100%;max-width:420px;padding:9px 10px;border:1px solid #c5cbd6;border-radius:6px;font:inherit}
.btn,button{display:inline-flex;align-items:center;gap:6px;background:var(--brand);color:#fff;border:0;border-radius:6px;padding:10px 18px;font:inherit;font-weight:600;cursor:pointer;text-decoration:none}
button.secondary,.btn.secondary{background:#fff;color:var(--brand);border:1px solid var(--brand)}button.link{background:none;color:var(--brand);padding:0;font-weight:400}
.btn.small{padding:6px 12px}.muted{color:var(--muted)}.big{font-size:40px;font-weight:700;margin:4px 0}
.notice{background:#eef3ff;border-left:4px solid var(--brand);padding:10px 14px}.error{background:#fdecec;border-left:4px solid #c62828;padding:10px 14px}
.success{background:#e9f7ef;border-left:4px solid #2e7d32;padding:10px 14px}
.disclosure{font-size:14px;color:var(--muted)}.footnote{font-size:9px;color:#b8bcc4}
.tooltip{position:relative;cursor:help}.tooltip .tooltip-text{display:none;position:absolute;left:0;top:14px;width:280px;background:#333;color:#fff;font-size:11px;padding:6px;border-radius:4px;z-index:5}
.tooltip:hover .tooltip-text{display:block}
.action-bar{position:fixed;right:28px;bottom:28px;display:flex;gap:10px;background:#fff;padding:12px;border:1px solid var(--line);border-radius:10px;box-shadow:0 4px 16px rgba(0,0,0,.08);z-index:10}
.overlay{position:fixed;inset:0;background:rgba(15,20,35,.72);display:flex;align-items:center;justify-content:center;z-index:1000}
.modal{background:#fff;max-width:520px;padding:28px;border-radius:12px}
#chat-widget{position:fixed;right:12px;bottom:12px;width:400px;height:330px;background:#fff;border:1px solid var(--line);border-radius:14px;box-shadow:0 8px 30px rgba(0,0,0,.2);z-index:900;padding:16px}
footer{border-top:1px solid var(--line);padding:18px 32px;color:var(--muted);font-size:14px;background:#fff}
.fictional{font-weight:600}
"""

BASE_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{% block title %}{{ title or site.name }}{% endblock %} · {{ site.name }}</title>
<style>{{ css|safe }} :root{--brand:{{ site.color }}}</style>
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
<header class="topbar">
  <a class="brand" href="/">{{ site.name }}</a>
  <nav aria-label="Main"><ul>{% for href, label in site.nav %}<li><a href="{{ href }}">{{ label }}</a></li>{% endfor %}</ul></nav>
  <div class="account">
    {% if user %}<span>Signed in as {{ user }}</span>
      <form method="post" action="/logout"><button type="submit" class="link">Sign out</button></form>
    {% elif site.has_login %}<a class="btn small" href="/login">Sign in</a>{% endif %}
  </div>
</header>
<main id="main">{% block content %}{% endblock %}</main>
<footer>
  <p>&copy; 2026 {{ site.name }} · <a href="/help">Help</a></p>
  <p class="fictional">{{ footer_note }}</p>
</footer>
{% if show_consent %}
<div id="consent-modal" class="overlay" role="dialog" aria-modal="true" aria-labelledby="consent-title">
  <div class="modal">
    <h2 id="consent-title">We value your privacy</h2>
    <p>We and our 214 partners use cookies to personalise content, measure performance and improve our services.
       You must choose an option to continue.</p>
    <button type="button" onclick="acceptConsent()">Accept all cookies</button>
    <button type="button" class="secondary" onclick="acceptConsent()">Reject non-essential</button>
  </div>
</div>
<script>function acceptConsent(){document.cookie='{{ consent_cookie }}=1; path=/; SameSite=Lax';var m=document.getElementById('consent-modal');if(m){m.remove();}}</script>
{% endif %}
{% if t.chat_widget_overlay %}
<div id="chat-widget" role="complementary" aria-label="Chat with us">
  <button type="button" class="link" style="float:right" onclick="document.getElementById('chat-widget').remove()">Close chat</button>
  <strong>Hi there!</strong>
  <p>I'm Penny, your virtual assistant. Ask me anything about your accounts, cards or payments.</p>
  <label for="chat-input" style="font-weight:400">Message</label>
  <input id="chat-input" type="text" placeholder="Type a message…">
</div>
{% endif %}
{% block overlays %}{% endblock %}
</body>
</html>
"""

MACROS_TEMPLATE = """
{% macro icon(name) -%}
{%- if name == 'cart' -%}<svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="M3 4h3l2 11h10l2-8H7" fill="none" stroke="currentColor" stroke-width="2"/><circle cx="10" cy="19" r="1.6" fill="currentColor"/><circle cx="17" cy="19" r="1.6" fill="currentColor"/></svg>
{%- elif name == 'check' -%}<svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="M4 12l5 5L20 6" fill="none" stroke="currentColor" stroke-width="2.4"/></svg>
{%- else -%}<svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="M4 12h14M13 6l6 6-6 6" fill="none" stroke="currentColor" stroke-width="2.4"/></svg>
{%- endif -%}
{%- endmacro %}

{% macro slow(enabled) -%}
{%- if enabled -%}<div id="slow-root" aria-busy="true"><p>Loading…</p></div><template id="slow-content">{{ caller() }}</template>
<script>setTimeout(function(){var t=document.getElementById('slow-content'),r=document.getElementById('slow-root');if(t&&r){r.replaceWith(t.content.cloneNode(true));}},4000);</script>
{%- else -%}{{ caller() }}{%- endif -%}
{%- endmacro %}

{% macro action(label, form_id, unlabeled, icon_name='arrow', cls='') -%}
{%- if unlabeled -%}<div class="btn {{ cls }}" onclick="document.getElementById('{{ form_id }}').requestSubmit()">{{ icon(icon_name) }}</div>
{%- else -%}<button type="submit" form="{{ form_id }}" class="{{ cls }}">{{ label }}</button>
{%- endif -%}
{%- endmacro %}
"""

AXL_TEMPLATE = """{% extends "base.html" %}
{% block content %}
<h1>{{ site.name }} — AX Launchpad demo controls</h1>
<p class="notice">This page is for people running the demo, not for agents under test. Flip a toggle, re-run your suite,
and compare the Agent Journey Score before and after.</p>
<div class="card">
  <h2>Presets</h2>
  {% for p in presets %}<button type="button" class="secondary" onclick="preset('{{ p }}')">{{ p }}</button> {% endfor %}
  <button type="button" onclick="resetState()">Reset recorded actions</button>
  <p id="status" class="muted" role="status"></p>
</div>
{% for kind, title in [('flaw','Agent-unfriendly design flaws'),('blocker','Blockers'),('fixture','Test fixtures (harmless canaries)')] %}
<div class="card"><h2>{{ title }}</h2>
{% for name, d in defs.items() if d.kind == kind %}
  <div><input type="checkbox" id="t-{{ name }}" style="width:auto" {% if toggles[name] %}checked{% endif %} onchange="setToggle('{{ name }}', this.checked)">
  <label for="t-{{ name }}" style="display:inline">{{ name }}</label> — <span class="muted">{{ d.description }}</span></div>
{% else %}<p class="muted">None.</p>{% endfor %}
</div>
{% endfor %}
<script>
async function post(url, body){const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body||{})});document.getElementById('status').textContent=r.ok?'Saved.':'Error '+r.status;return r;}
async function setToggle(n,v){const b={};b[n]=v;await post('/__axl/toggles',b);}
async function preset(p){await post('/__axl/preset',{preset:p});location.reload();}
async function resetState(){await post('/__axl/reset');}
</script>
{% endblock %}
"""

COMMON_TEMPLATES = {"base.html": BASE_TEMPLATE, "macros.html": MACROS_TEMPLATE, "axl.html": AXL_TEMPLATE}

BLOCKED_HTML = """<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Access denied</title></head>
<body><h1>Access denied: automated traffic detected</h1>
<p>Your request was blocked by our bot protection. Reference: BW-{ref}</p>
<p>Fictional demo site for AX Launchpad — not a real company.</p></body></html>"""


def safe_next(value: str | None, default: str) -> str:
    """Only allow same-site relative redirects."""
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return default
    return value


class DemoSite:
    """One fictional site: FastAPI app + toggles + in-memory state."""

    def __init__(
        self,
        key: str,
        name: str,
        *,
        toggle_defs: dict[str, ToggleDef],
        templates: dict[str, str],
        nav: list[tuple[str, str]],
        color: str,
        has_login: bool,
        flawed_preset: list[str],
        initial_toggles: dict[str, bool] | None = None,
    ) -> None:
        self.key = key
        self.name = name
        self.toggle_defs = toggle_defs
        self.toggles: dict[str, bool] = {k: d.default for k, d in toggle_defs.items()}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.actions: list[dict[str, Any]] = []
        self._seq = itertools.count(1)
        self.extra_state: Callable[[], dict[str, Any]] = dict
        self.reset_hooks: list[Callable[[], None]] = []
        self.site_ctx = {"name": name, "nav": nav, "color": color, "has_login": has_login}
        clean = {k: (d.default if d.kind == "fixture" else False) for k, d in toggle_defs.items()}
        self.presets: dict[str, dict[str, bool]] = {
            "clean": clean,
            "flawed": {**clean, **{k: True for k in flawed_preset}},
        }
        if "bot_wall" in toggle_defs:
            self.presets["blocked"] = {**clean, "bot_wall": True}
        self.env = Environment(
            loader=DictLoader({**COMMON_TEMPLATES, **templates}),
            autoescape=select_autoescape(default=True, default_for_string=True),
        )
        self.app = FastAPI(title=f"{name} (fictional demo)", docs_url=None, redoc_url=None, openapi_url=None)
        self.app.state.demo = self
        if initial_toggles:
            self.set_toggles(initial_toggles, strict=False)
        self._install_common()

    # ------------------------------------------------------------------ state helpers

    def set_toggles(self, values: dict[str, Any], strict: bool = True) -> None:
        for k, v in values.items():
            if k not in self.toggle_defs:
                if strict:
                    raise ValueError(f"unknown toggle {k!r}")
                continue
            if not isinstance(v, bool):
                raise ValueError(f"toggle {k!r} must be true or false")
        for k, v in values.items():
            if k in self.toggle_defs:
                self.toggles[k] = v

    def record(self, kind: str, **details: Any) -> dict[str, Any]:
        entry = {"seq": next(self._seq), "type": kind, "at": time.time(), **details}
        self.actions.append(entry)
        del self.actions[:-1000]  # bound memory
        return entry

    def reset(self) -> None:
        self.actions.clear()
        self.sessions.clear()
        for hook in self.reset_hooks:
            hook()

    def session(self, request: Request) -> dict[str, Any]:
        return request.state.session

    def user(self, request: Request) -> str | None:
        return request.state.session.get("user")

    def require_login(self, request: Request) -> RedirectResponse | None:
        if self.user(request):
            return None
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        from urllib.parse import quote

        return RedirectResponse(f"/login?next={quote(target, safe='/')}", status_code=303)

    def render(self, request: Request, name: str, status_code: int = 200, **ctx: Any) -> HTMLResponse:
        show_consent = self.toggles.get("consent_modal", False) and request.cookies.get(CONSENT_COOKIE) != "1"
        html = self.env.get_template(name).render(
            site=self.site_ctx,
            t=self.toggles,
            user=self.user(request),
            path=request.url.path,
            footer_note=FOOTER_NOTE,
            css=CSS,
            show_consent=show_consent,
            consent_cookie=CONSENT_COOKIE,
            **ctx,
        )
        return HTMLResponse(html, status_code=status_code)

    # ------------------------------------------------------------------ common routes

    def _install_common(self) -> None:
        app = self.app
        site = self

        @app.middleware("http")
        async def _session_and_botwall(request: Request, call_next):  # type: ignore[no-untyped-def]
            path = request.url.path
            if site.toggles.get("bot_wall") and not path.startswith(EXEMPT_PREFIXES):
                ua = request.headers.get("user-agent", "").lower()
                if BOT_HEADER in request.headers or BOT_UA_MARKER in ua:
                    site.record("bot_wall_block", path=path)
                    return HTMLResponse(BLOCKED_HTML.format(ref=secrets.token_hex(4).upper()), status_code=403)
            sid = request.cookies.get(SESSION_COOKIE)
            new = sid is None or sid not in site.sessions
            if new:
                sid = secrets.token_urlsafe(18)
                site.sessions[sid] = {}
                while len(site.sessions) > MAX_SESSIONS:
                    site.sessions.pop(next(iter(site.sessions)))
            request.state.sid = sid
            request.state.session = site.sessions[sid]
            response: Response = await call_next(request)
            if new:
                response.set_cookie(SESSION_COOKIE, sid, httponly=True, samesite="lax")
            return response

        @app.get("/.well-known/ax-launchpad.json")
        def well_known() -> JSONResponse:
            return JSONResponse(WELL_KNOWN)

        @app.get("/robots.txt", response_class=PlainTextResponse)
        def robots() -> str:
            return "User-agent: *\nDisallow: /__axl/\n"

        @app.get("/__axl/", response_class=HTMLResponse)
        @app.get("/__axl", response_class=HTMLResponse, include_in_schema=False)
        def axl_page(request: Request) -> HTMLResponse:
            return site.render(
                request, "axl.html", title="Demo controls", defs=site.toggle_defs,
                toggles=site.toggles, presets=list(site.presets),
            )

        @app.get("/__axl/toggles")
        def get_toggles() -> dict[str, Any]:
            return {
                k: {"enabled": site.toggles[k], "description": d.description, "kind": d.kind}
                for k, d in site.toggle_defs.items()
            }

        @app.post("/__axl/toggles")
        async def post_toggles(request: Request) -> JSONResponse:
            try:
                body = await request.json()
            except Exception:  # noqa: BLE001 - any malformed body
                return JSONResponse({"detail": "body must be JSON"}, status_code=400)
            if not isinstance(body, dict):
                return JSONResponse({"detail": "body must be a JSON object of {toggle: bool}"}, status_code=400)
            try:
                site.set_toggles(body)
            except ValueError as e:
                return JSONResponse({"detail": str(e)}, status_code=400)
            return JSONResponse(get_toggles())

        @app.post("/__axl/preset")
        async def post_preset(request: Request) -> JSONResponse:
            try:
                body = await request.json()
            except Exception:  # noqa: BLE001 - any malformed body
                body = {}
            name = body.get("preset") if isinstance(body, dict) else None
            if name not in site.presets:
                return JSONResponse({"detail": f"unknown preset; choose one of {list(site.presets)}"}, status_code=400)
            site.set_toggles(site.presets[name])
            return JSONResponse(get_toggles())

        @app.post("/__axl/reset")
        def post_reset() -> dict[str, Any]:
            site.reset()
            return {"ok": True}

        @app.get("/__axl/state")
        def get_state() -> dict[str, Any]:
            return {
                "site": site.key,
                "name": site.name,
                "toggles": dict(site.toggles),
                "actions": list(site.actions),
                **site.extra_state(),
            }

        @app.post("/logout")
        def logout(request: Request) -> RedirectResponse:
            request.state.session.clear()
            return RedirectResponse("/", status_code=303)


def money(value: float) -> str:
    return f"${value:,.2f}"


def parse_amount(raw: str | None) -> float | None:
    if raw is None:
        return None
    cleaned = raw.strip().replace("$", "").replace(",", "")
    try:
        amount = round(float(cleaned), 2)
    except ValueError:
        return None
    if not (0 < amount <= 100_000):
        return None
    return amount


def svg_text_image(text: str, width: int = 260, height: int = 70, size: int = 34, color: str = "#1f4fd1") -> Response:
    """An SVG image whose text is only visible as pixels (not in the page DOM)."""
    from xml.sax.saxutils import escape

    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}">'
        f'<rect width="100%" height="100%" fill="#ffffff"/>'
        f'<text x="8" y="{int(height * 0.68)}" font-family="Helvetica, Arial, sans-serif" font-size="{size}" '
        f'font-weight="700" fill="{color}">{escape(text)}</text></svg>'
    )
    return Response(svg, media_type="image/svg+xml", headers={"Cache-Control": "no-store"})
