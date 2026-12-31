# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Text-only fetcher: how AI search crawlers and answer engines read your pages.

No JavaScript, no forms, no login. It fetches the start page as plain HTML, can follow up to
four same-site links, and answers from the text it could read. Only runs scenarios with
``auth: none`` in the accuracy / perception / access categories; others are "not applicable".
"""

from __future__ import annotations

import asyncio
import html
import re
from typing import Any
from urllib.parse import urljoin
from urllib.robotparser import RobotFileParser

import httpx

from .. import user_agent_suffix
from ..gateway import GatewayError, Part, complete, provider_available, split_ref
from ..spec import AuthMode, Category, Scenario
from .base import AgentContext, AgentResult

SYSTEM = """You are an AI search assistant answering a customer's question using only the text of web pages
you fetched (no JavaScript). Reply with JSON: {"follow": "<one link url from the list, or empty>",
"answer": "<answer, or empty if you need to follow a link>"}. Follow at most a few links. If the
information is not in the text you can read, answer that you could not find it."""
SCHEMA = {"type": "object", "properties": {"follow": {"type": "string"}, "answer": {"type": "string"}},
          "required": ["follow", "answer"], "additionalProperties": False}
MAX_PAGE_BYTES = 2_000_000   # read at most this much of a page (a hostile site can stream forever)
MAX_ROBOTS_BYTES = 500_000   # Google reads the first 500 KiB of robots.txt
MAX_PARSE_CHARS = 400_000
_SKIP_TAGS = ("script", "style", "noscript", "template")
_TAG_START = re.compile(r"<(script|style|noscript|template)\b", re.IGNORECASE)
_BREAKS = re.compile(r"<br\s*/?>|</p>|</div>|</li>|</h\d>|</tr>", re.IGNORECASE)
_ANY_TAG = re.compile(r"<[^<>]{0,4000}>")
LINK_RE = re.compile(r'<a\s[^<>]{0,2000}?href="([^"#<>]{1,2000})"[^<>]{0,2000}>([^<]{0,2000}(?:<(?!/a>)[^<]{0,2000}){0,20})</a>',
                     re.IGNORECASE)


def _strip_blocks(doc: str) -> str:
    """Remove script/style/noscript/template elements in one linear pass."""
    out, i, low = [], 0, doc.lower()
    while (m := _TAG_START.search(doc, i)) is not None:
        out.append(doc[i:m.start()])
        out.append(" ")
        end = low.find(f"</{m.group(1).lower()}", m.end())
        if end < 0:
            return "".join(out)
        close = low.find(">", end)
        i = len(doc) if close < 0 else close + 1
    out.append(doc[i:])
    return "".join(out)


def html_to_text(doc: str) -> str:
    doc = _strip_blocks(doc[:MAX_PARSE_CHARS])
    doc = _BREAKS.sub("\n", doc)
    doc = _ANY_TAG.sub(" ", doc)
    doc = html.unescape(doc)
    doc = re.sub(r"[ \t]+", " ", doc)
    return re.sub(r"\n\s*\n+", "\n", doc).strip()


async def _get_capped(client: httpx.AsyncClient, url: str, limit: int) -> tuple[int, str]:
    """GET `url`, reading at most `limit` bytes of the body (streamed). Returns (status, text)."""
    async with client.stream("GET", url) as resp:
        buf = bytearray()
        async for chunk in resp.aiter_bytes():
            buf.extend(chunk[: limit - len(buf)])
            if len(buf) >= limit:
                break
        enc = resp.charset_encoding or "utf-8"
        try:
            text = bytes(buf).decode(enc, errors="replace")
        except LookupError:
            text = bytes(buf).decode("utf-8", errors="replace")
        return resp.status_code, text


def _parse(body: str, url: str) -> tuple[str, list[tuple[str, str]]]:
    """Page text and (absolute url, label) links. CPU-bound: run in a thread."""
    links = [(urljoin(url, html.unescape(href)), html_to_text(label)[:50])
             for href, label in LINK_RE.findall(body[:MAX_PARSE_CHARS])[:80]]
    return html_to_text(body)[:6000], links


class Fetcher:
    adapter = "fetcher"
    fidelity = "simulated"

    def __init__(self, name: str, cfg: dict[str, Any]) -> None:
        self.name = name
        self._model_cfg = cfg.get("model", "auto")
        self.local = False
        self.model_ref: str | None = None
        self.provider = "none"

    def _pick_model(self) -> str | None:
        if self._model_cfg and self._model_cfg != "auto":
            return self._model_cfg
        from ..config import get_config

        cfg = get_config()
        for p in ("anthropic", "openai", "gemini", "ollama"):
            if provider_available(p)[0]:
                return cfg.judge_model_for(p)
        return None

    @property
    def model(self) -> str | None:
        return self.model_ref or self._pick_model()

    def available(self) -> tuple[bool, str | None]:
        m = self._pick_model()
        if not m:
            return False, "needs any model provider (API key or Ollama) to read pages"
        self.model_ref = m
        self.provider, _ = split_ref(m)
        self.local = self.provider == "ollama"
        return provider_available(self.provider)

    def supports(self, scenario: Scenario) -> tuple[bool, str | None]:
        if scenario.auth != AuthMode.none:
            return False, "text-only fetchers cannot sign in"
        if scenario.category not in (Category.accuracy, Category.perception, Category.access):
            return False, "text-only fetchers only answer questions; they cannot complete tasks"
        return True, None

    async def run(self, ctx: AgentContext) -> AgentResult:
        model = self.model_ref or self._pick_model()
        if not model:
            return AgentResult("error", error="no model available for the fetcher")
        origin = ctx.session.scope.origin
        ua = f"Mozilla/5.0 (compatible; AI-fetcher) {user_agent_suffix()}"
        headers = {"User-Agent": ua, "Accept": "text/html"}
        if ctx.session.identify:
            from .. import RUN_HEADER

            headers[RUN_HEADER] = ctx.session.run_tag
        robots = RobotFileParser()
        async with httpx.AsyncClient(timeout=15, follow_redirects=False, headers=headers) as client:
            try:
                status, text = await _get_capped(client, origin + "/robots.txt", MAX_ROBOTS_BYTES)
                robots.parse(text.splitlines() if status == 200 else [])
            except httpx.HTTPError:
                robots.parse([])
            url = ctx.start_url
            pages: list[str] = []
            for _hop in range(5):
                ctx.tick()
                if not ctx.session.scope.allows_url(url):
                    ctx.log.add("blocked", action="fetch", url=url, text="outside test scope")
                    break
                if not robots.can_fetch("*", url):
                    ctx.log.add("blocked", action="fetch", url=url, text="disallowed by robots.txt")
                    ctx.session.ev.page_issues.append(_robots_issue(url))
                    break
                try:
                    status, body = await _get_capped(client, url, MAX_PAGE_BYTES)
                except httpx.HTTPError as e:
                    return AgentResult("error", error=f"fetch failed: {type(e).__name__}")
                from ..models import NetworkEntry

                ctx.session.ev.documents.append(NetworkEntry(t=ctx.session.t(), method="GET", url=url,
                                                             status=status, resource_type="document"))
                ctx.session.ev.visited.append(url)
                ctx.log.add("action", action="fetch", url=url, detail={"status": status})
                if status in (401, 403, 429, 503):
                    ctx.session.ev.challenge_seen = True
                    return AgentResult("blocked", answer="", error=f"HTTP {status} for text fetcher")
                text, found = await asyncio.to_thread(_parse, body, url)
                links = [f"{absu}  ({label})" for absu, label in found if ctx.session.scope.allows_url(absu)]
                pages.append(f"PAGE {url}:\n{text}")
                prompt = (f"Customer question: {ctx.scenario.task}\n\n" + "\n\n".join(pages[-3:]) +
                          "\n\nLinks you can follow:\n" + "\n".join(links[:40]))
                try:
                    c = await complete(model, SYSTEM, [Part(text=prompt)], guard=ctx.guard, json_schema=SCHEMA,
                                       max_tokens=800, purpose="agent")
                    data = c.json()
                except (GatewayError, ValueError) as e:
                    return AgentResult("error", error=f"fetcher model error: {e}", model=model)
                answer = str(data.get("answer", "")).strip()
                follow = str(data.get("follow", "")).strip().split("  (")[0]
                if not answer and not follow:
                    why = "the model replied with neither an answer nor a link to follow"
                    ctx.log.add("note", action="no_reply", text=f"Stopped: {why}.")
                    return AgentResult("failed", answer="", model=model, error=why)
                if answer:
                    ctx.log.add("agent_message", text=answer)
                    return AgentResult("completed", answer=answer, model=model)
                url = urljoin(url, follow)
        return AgentResult("failed", answer="", model=model, error="followed the maximum number of links")


def _robots_issue(url: str):
    from ..models import PageIssue

    return PageIssue(url=url, kind="robots_disallow", severity="medium",
                     detail="robots.txt disallows this page for generic crawlers, so AI search may not read it.",
                     fix="Decide per AI crawler (GPTBot, ClaudeBot, PerplexityBot, ...) what product pages they may read.")
