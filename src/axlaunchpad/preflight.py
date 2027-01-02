# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""`axl preflight`: fast, deterministic checks of what an AI agent meets before it starts a journey.

No model calls and no browser. It reads a handful of public files on one origin:
- robots.txt rules per AI agent, read by product token. We never *send* another vendor's user
  agent; we identify as AX Launchpad.
- llms.txt, sitemap, meta/X-Robots-Tag directives
- whether the start page has content without JavaScript
- structured data
- whether an identified, plain HTTP client gets challenged
- agent-protocol discovery documents (Poppy, A2A, AI Catalog, UCP, Web Bot Auth): ways an agent
  may skip the browser path. Reported as info, never as a failure.

What it may fetch comes from `authorise`: an authorised target's paths, or for a public site nobody
authorised, its robots.txt rules for AX Launchpad. Every URL and every redirect hop is checked;
what the rules leave out is reported as not fetched. Connections go only to addresses checked once
per run, and no wait outlasts the time budget, however slowly a site answers.

Journeys (`axl run`) tell you whether agents can finish tasks; preflight tells you in seconds what
might stop them.
"""

from __future__ import annotations

import html
import json
import re
import socket
import threading
import time
import unicodedata
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpcore
import httpx

from . import RUN_HEADER, user_agent_suffix
from .browser import CHALLENGE_MARKERS
from .verification import MAX_ROBOTS_BYTES, Scope, is_loopback_host, is_private_host, origin_of, parse_robots

if TYPE_CHECKING:
    from .db import Target

Status = Literal["pass", "warn", "fail", "info"]

# Product tokens as published by each operator (December 2026). "acts_for_user" agents fetch a page
# because a person asked them to; blocking them blocks your customers' assistants. Training crawlers
# are a content-licensing decision, not a customer-experience one.
AI_AGENTS: list[tuple[str, str, str]] = [
    ("ChatGPT-User", "OpenAI", "acts_for_user"),
    ("Claude-User", "Anthropic", "acts_for_user"),
    ("Perplexity-User", "Perplexity", "acts_for_user"),
    ("Meta-ExternalFetcher", "Meta", "acts_for_user"),
    ("OAI-SearchBot", "OpenAI", "search"),
    ("Claude-SearchBot", "Anthropic", "search"),
    ("PerplexityBot", "Perplexity", "search"),
    ("GPTBot", "OpenAI", "training"),
    ("ClaudeBot", "Anthropic", "training"),
    ("Google-Extended", "Google", "training"),
    ("Applebot-Extended", "Apple", "training"),
    ("CCBot", "Common Crawl", "training"),
    ("Meta-ExternalAgent", "Meta", "training"),
]
KIND_LABEL = {"acts_for_user": "acting for a customer", "search": "AI search", "training": "model training"}

# Cookie/header fingerprints of bot-management products (detected passively from our own response).
BOT_VENDORS: list[tuple[str, tuple[str, ...]]] = [
    ("Cloudflare", ("cf-mitigated", "__cf_bm", "cf_clearance", "cf-chl")),
    ("Akamai", ("_abck", "ak_bmsc", "bm_sz")),
    ("DataDome", ("datadome", "x-datadome")),
    ("HUMAN (PerimeterX)", ("_px3", "_pxhd", "px-captcha", "_pxvid")),
    ("Imperva", ("incap_ses", "visid_incap", "_incapsula_")),
    ("Kasada", ("x-kpsdk",)),
    ("AWS WAF", ("aws-waf-token", "x-amzn-waf")),
]
MAX_BODY = 2_000_000
# Pages are untrusted. We scan at most this much of one, and every pattern below is bounded and
# stops at the next "<", so hostile markup (thousands of unclosed tags) costs linear time.
SCAN_LIMIT = 600_000
REQUEST_BUDGET_S = 20.0   # one fetch, including a server that drips its body slowly
TOTAL_BUDGET_S = 60.0     # the whole preflight
_BLOCKS = ("script", "style", "noscript", "template")
_OPEN_RE = re.compile(r"<(script|style|noscript|template)\b([^<>]{0,2000})>", re.I)
_CLOSE_RE = {t: re.compile(rf"</{t}[ \t\r\n]{{0,20}}>", re.I) for t in _BLOCKS}
_LINEBREAK_RE = re.compile(r"<br\b[^<>]{0,200}>|</(?:p|div|li|h\d|tr)[ \t\r\n]{0,20}>", re.I)
_TAG_RE = re.compile(r"<[^<>]{0,4000}>")
_META_RE = re.compile(r"<meta\b([^<>]{0,4000})>", re.I)
_ATTR_RE = re.compile(r"""([a-zA-Z_:][-a-zA-Z0-9_:.]{0,60})[ \t\r\n]{0,10}=[ \t\r\n]{0,10}"""
                      r"""(?:"([^"]{0,4000})"|'([^']{0,4000})'|([^\s"'=<>`]{1,4000}))""")
_JSONLD_TYPE_RE = re.compile(r"""type[ \t\r\n]{0,10}=[ \t\r\n]{0,10}["']?application/ld\+json""", re.I)
MAX_JSONLD_BLOCKS = 20
MAX_JSONLD_NODES = 20_000
PROTOCOL_BUDGET_S = 10.0    # all protocol discovery fetches together; they run alongside the checks above
MAX_PROTOCOL_BODY = 512_000  # discovery documents are small; a larger one is reported, not parsed
# Control, format (zero-width, bidi, tag), lone surrogate and line/paragraph separator characters.
_HIDDEN = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


def clean_text(value: object) -> str:
    """Site text made safe to show and to encode: every control, format (zero-width, bidi, tag) or
    separator character becomes a space, and a lone surrogate (valid in a JSON escape) becomes U+FFFD."""
    s = str(value)
    if s.isascii() and s.isprintable():
        return s
    out = []
    for ch in s:
        cat = unicodedata.category(ch)
        out.append(ch if cat not in _HIDDEN else "\ufffd" if cat == "Cs" else " ")
    return "".join(out)


def _attrs(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in _ATTR_RE.finditer(raw):
        out.setdefault(m.group(1).lower(), next((g for g in m.groups()[1:] if g is not None), ""))
    return out


def scan_html(doc: str) -> tuple[str, list[str], list[str]]:
    """One linear pass over a page: (visible text, JSON-LD blocks, robots/googlebot meta directives).

    Script, style, noscript and template contents are not text. An unclosed block runs to the end
    of the page, as in a browser.
    """
    doc = doc[:SCAN_LIMIT]
    parts: list[str] = []
    jsonld: list[str] = []
    pos = 0
    while True:
        m = _OPEN_RE.search(doc, pos)
        if m is None:
            parts.append(doc[pos:])
            break
        parts.append(doc[pos:m.start()])
        name = m.group(1).lower()
        close = _CLOSE_RE[name].search(doc, m.end())
        end = close.start() if close else len(doc)
        if name == "script" and _JSONLD_TYPE_RE.search(m.group(2)) and len(jsonld) < MAX_JSONLD_BLOCKS:
            jsonld.append(doc[m.end():end])
        if close is None:
            break
        pos = close.end()
    rest = " ".join(parts)
    directives = []
    for m in _META_RE.finditer(rest):
        a = _attrs(m.group(1))
        if a.get("name", "").strip().lower() in ("robots", "googlebot") and a.get("content"):
            directives.append(html.unescape(a["content"]).strip().lower()[:200])
    text = _TAG_RE.sub(" ", _LINEBREAK_RE.sub("\n", rest))
    return " ".join(html.unescape(text).split()), jsonld, directives[:20]


@dataclass
class Finding:
    check: str
    status: Status
    title: str
    detail: str = ""
    fix: str | None = None

    def __post_init__(self) -> None:  # titles and details quote the site: keep them printable and encodable
        self.title, self.detail = clean_text(self.title), clean_text(self.detail)
        self.fix = None if self.fix is None else clean_text(self.fix)


@dataclass
class PreflightReport:
    url: str
    findings: list[Finding] = field(default_factory=list)
    robots: list[dict[str, str | bool]] = field(default_factory=list)

    def add(self, check: str, status: Status, title: str, detail: str = "", fix: str | None = None) -> None:
        self.findings.append(Finding(check, status, title, detail, fix))

    @property
    def worst(self) -> Status:
        order = {"fail": 3, "warn": 2, "info": 1, "pass": 0}
        return max((f.status for f in self.findings), key=order.__getitem__, default="pass")

    def to_dict(self) -> dict:
        return {"url": self.url, "worst": self.worst, "findings": [asdict(f) for f in self.findings],
                "robots": self.robots}


def analyse_robots(robots_txt: str | None, url: str) -> list[dict[str, str | bool]]:
    """Which AI agents robots.txt allows to read `url` (pure function; easy to test)."""
    rp = RobotFileParser()
    rp.parse((robots_txt or "").removeprefix("\ufeff").splitlines())
    return [{"agent": token, "operator": op, "kind": kind, "allowed": rp.can_fetch(token, url)}
            for token, op, kind in AI_AGENTS]


def _jsonld_types(blocks: list[str]) -> list[str]:
    """schema.org @type values in the page's JSON-LD blocks (walked iteratively: depth can't crash us)."""
    types: set[str] = set()
    for block in blocks[:MAX_JSONLD_BLOCKS]:
        try:
            stack: list[object] = [json.loads(block)]
        except (ValueError, RecursionError):
            types.add("(invalid JSON-LD)")
            continue
        seen = 0
        while stack and seen < MAX_JSONLD_NODES:
            node = stack.pop()
            seen += 1
            if isinstance(node, dict):
                t = node.get("@type")
                for x in ([t] if isinstance(t, str) else t if isinstance(t, list) else []):
                    if isinstance(x, str) and x.strip():
                        types.add(" ".join(clean_text(x[:400]).split())[:80])
                stack.extend(node.values())
            elif isinstance(node, list):
                stack.extend(node)
    return sorted(types)[:50]


def _same_origin(url: str, origin: str) -> bool:
    try:
        return origin_of(url) == origin
    except ValueError:  # not http(s), no host, port out of range...: never ours
        return False


def _vendors(resp: httpx.Response) -> list[str]:
    hay = " ".join([*(k.lower() for k in resp.headers), *(v.lower() for v in resp.headers.get_list("set-cookie"))])
    return [name for name, marks in BOT_VENDORS if any(m in hay for m in marks)]


@dataclass
class _Fetch:
    resp: httpx.Response | None
    url: str                  # the final URL, or the one we refused to fetch or follow
    body: bytes = b""
    redirected: bool = False  # at least one same-origin redirect was followed
    too_big: bool = False     # the body passed the size cap and was cut off
    slow: bool = False        # the body was still arriving when the request's time ran out
    # "", "network", "timeout", "off_origin", "bad_redirect", "redirects", or a URL the scope rules out:
    # "robots" (robots.txt disallows it for AX Launchpad) or "scope" (outside the authorised paths)
    error: str = ""


# --- Connections ---------------------------------------------------------------------------------
# httpx's timeouts apply to each read, so a server that sends one byte just inside every timeout holds
# a request open indefinitely. And httpx resolves the host again on every connection, so a DNS answer
# that changes mid-run (rebinding) could point a request at an internal address. Every preflight
# connection goes through _Guard instead: to an address resolved and checked once per run, with each
# connect, TLS handshake, read and write limited to the time left before the request's deadline.


@dataclass(frozen=True)
class _Route:
    host: str                        # the host as the HTTP stack names it (IDNA; IPv6 without brackets)
    addresses: tuple[str, ...] = ()  # the checked addresses connections are pinned to
    proxy: str | None = None         # a proxy from the environment instead: it resolves names itself


def _env_proxy(origin: str) -> str | None:
    """The proxy the environment sets for `origin` (HTTPS_PROXY, ALL_PROXY, NO_PROXY...), as httpx reads it."""
    parts = urlsplit(origin)
    proxies = urllib.request.getproxies()
    proxy = proxies.get(parts.scheme) or proxies.get("all")
    if not proxy or urllib.request.proxy_bypass(parts.hostname or ""):
        return None
    return proxy if "://" in proxy else f"http://{proxy}"


def _route(origin: str, allow_internal: bool) -> tuple[_Route | None, str]:
    """Resolve the origin's host once and check every address: public only, unless `allow_internal` (loopback
    or an allowlisted internal host). (None, why) when there is nowhere safe to connect. Behind a proxy, the
    proxy resolves names and is the egress control (docs/SECURITY.md)."""
    try:
        u = httpx.URL(origin)
        host = u.raw_host.decode("ascii")
    except (httpx.InvalidURL, ValueError):  # e.g. a host IDNA can't encode
        return None, f"{clean_text(origin)} is not an address preflight can connect to"
    proxy = _env_proxy(origin)
    if proxy:
        return _Route(host, proxy=proxy), ""
    try:
        infos = socket.getaddrinfo(host, u.port or (443 if u.scheme == "https" else 80), type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return None, f"{host} could not be resolved"
    addresses = tuple(dict.fromkeys(str(info[4][0]) for info in infos))
    if not addresses:
        return None, f"{host} could not be resolved"
    bad = None if allow_internal else next((a for a in addresses if is_private_host(a.split("%", 1)[0])), None)
    if bad:
        return None, (f"{host} resolves to a private address ({bad}); preflight connects to it only if an admin "
                      "allowlists the host")
    return _Route(host, addresses), ""


class _Guard(httpcore.NetworkBackend):
    """The only way preflight's HTTP clients connect (one per client, so one per thread). `stop_at` is the
    current request's deadline: no wait runs past it, however slowly the server sends (CPython bounds a TLS
    handshake and each read by the socket timeout as a whole)."""

    def __init__(self, route: _Route) -> None:
        self.route = route
        self.stop_at = time.monotonic()
        self._sync = httpcore.SyncBackend()

    def left(self, timeout: float | None, exc: type[Exception]) -> float:
        left = self.stop_at - time.monotonic()
        if left <= 0:
            raise exc("preflight's time for this request ran out")
        return left if timeout is None else min(timeout, left)

    def connect_tcp(self, host: str, port: int, timeout: float | None = None, local_address: str | None = None,
                    socket_options: Any = None) -> httpcore.NetworkStream:
        if self.route.proxy:
            candidates: tuple[str, ...] = (host,)  # the proxy, which connects to the site for us
        elif host == self.route.host:
            candidates = self.route.addresses
        else:
            raise httpcore.ConnectError(f"preflight connects only to {self.route.host}")
        error: Exception = httpcore.ConnectError(f"no address to connect to for {host}")
        for address in candidates:
            try:
                stream = self._sync.connect_tcp(address, port, self.left(timeout, httpcore.ConnectTimeout),
                                                local_address, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                error = e
                continue
            return _Stream(stream, self)
        raise error

    def connect_unix_socket(self, path: str, timeout: float | None = None,
                            socket_options: Any = None) -> httpcore.NetworkStream:
        raise httpcore.ConnectError("preflight doesn't use Unix sockets")

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class _Stream(httpcore.NetworkStream):
    def __init__(self, inner: httpcore.NetworkStream, guard: _Guard) -> None:
        self._inner, self._guard = inner, guard

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._inner.read(max_bytes, self._guard.left(timeout, httpcore.ReadTimeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._inner.write(buffer, self._guard.left(timeout, httpcore.WriteTimeout))

    def close(self) -> None:
        self._inner.close()

    def start_tls(self, ssl_context: Any, server_hostname: str | None = None,
                  timeout: float | None = None) -> httpcore.NetworkStream:
        inner = self._inner.start_tls(ssl_context, server_hostname, self._guard.left(timeout, httpcore.ConnectTimeout))
        return _Stream(inner, self._guard)

    def get_extra_info(self, info: str) -> Any:
        return self._inner.get_extra_info(info)


def _transport(route: _Route, guard: _Guard) -> httpx.HTTPTransport:
    transport = httpx.HTTPTransport(proxy=route.proxy)
    pool = getattr(transport, "_pool", None)
    if not hasattr(pool, "_network_backend"):  # pragma: no cover - an httpx/httpcore we haven't seen
        raise RuntimeError("this httpx version isn't supported: preflight can't bound its connections")
    pool._network_backend = guard  # type: ignore[union-attr]
    return transport


class _Client:
    """Same-origin GETs only, redirects followed manually and only within the origin and the scope."""

    def __init__(self, origin: str, identify: bool, deadline: float, scope: Scope | None, route: _Route) -> None:
        headers = {"User-Agent": f"Mozilla/5.0 (compatible; AXLaunchpad-preflight) {user_agent_suffix()}",
                   "Accept": "text/html,text/plain,application/xml;q=0.9,*/*;q=0.5"}
        if identify:
            headers[RUN_HEADER] = "preflight"
        self.origin = origin
        self.scope = scope
        self.paths = replace(scope, robots_rules=[]) if scope else None  # the authorised paths alone
        self.guard = _Guard(route)
        self.http = httpx.Client(timeout=15, follow_redirects=False, headers=headers,
                                 transport=_transport(route, self.guard))
        self.deadline = deadline

    def _refused(self, url: str) -> str:
        """'scope' (outside the authorised paths) or 'robots' (robots.txt disallows it for AX Launchpad)
        when the scope rules `url` out, else ''. /robots.txt itself is always read."""
        if self.scope is None or self.paths is None or urlsplit(url).path == "/robots.txt":
            return ""
        if not self.paths.allows_url(url):
            return "scope"
        return "" if self.scope.allows_url(url) else "robots"

    def fetch(self, url: str, max_body: int = MAX_BODY, accept: str | None = None) -> _Fetch:
        """GET within the origin and the scope; every redirect hop is checked like the first URL. resp is
        None on a network error, an off-origin or malformed redirect, a URL the scope rules out, too many
        redirects, or when the time budget is used up."""
        redirected = False
        for _ in range(4):
            if not _same_origin(url, self.origin):
                return _Fetch(None, url, redirected=redirected, error="off_origin")
            try:
                target = httpx.URL(url)  # as it will be sent: the checks see the path the server gets
                refused = self._refused(self.origin + target.raw_path.decode("ascii"))
            except (httpx.InvalidURL, ValueError):
                return _Fetch(None, url, redirected=redirected, error="bad_redirect" if redirected else "network")
            if refused:
                return _Fetch(None, url, redirected=redirected, error=refused)
            now = time.monotonic()
            if now > self.deadline:
                return _Fetch(None, url, redirected=redirected, error="timeout")
            stop_at = min(self.deadline, now + REQUEST_BUDGET_S)
            self.guard.stop_at = stop_at  # no connect, handshake or read outlasts it (see _Guard)
            body = bytearray()
            too_big = slow = False
            try:
                with self.http.stream("GET", target, timeout=httpx.Timeout(max(0.05, min(15.0, stop_at - now))),
                                      headers={"Accept": accept} if accept else None) as r:
                    for chunk in r.iter_bytes():
                        body += chunk
                        if len(body) > max_body:
                            too_big = True
                            del body[max_body:]
                            break
                        if time.monotonic() > stop_at:
                            slow = True
                            break
            except httpx.TimeoutException:
                return _Fetch(None, url, redirected=redirected, error="timeout")
            except (httpx.HTTPError, httpx.InvalidURL, ValueError):
                return _Fetch(None, url, redirected=redirected, error="network")
            if r.is_redirect and r.headers.get("location"):
                try:
                    url = urljoin(url, r.headers["location"])
                except ValueError:
                    return _Fetch(None, url, redirected=redirected, error="bad_redirect")
                redirected = True
                continue
            return _Fetch(r, url, bytes(body), redirected, too_big, slow)
        return _Fetch(None, url, redirected=redirected, error="redirects")

    def close(self) -> None:
        self.http.close()


def _text(f: _Fetch, charset: str | None = None) -> str:
    try:
        return f.body.decode(charset or (f.resp.encoding if f.resp else None) or "utf-8", errors="replace")
    except LookupError:  # unknown charset in Content-Type
        return f.body.decode("utf-8", errors="replace")


def _unfetched(f: _Fetch) -> str:
    """Why a fetch has no answer worth reading, in a few words; '' when it has one (whatever its status)."""
    if f.error in ("robots", "scope"):
        rule = "robots.txt disallows it" if f.error == "robots" else "outside the authorised paths"
        return (f"redirects to {_clip(urlsplit(f.url).path, 80)}: not fetched, {rule}" if f.redirected
                else f"not fetched: {rule}")
    if f.error == "timeout" or f.slow:
        return "timed out"
    if f.error == "off_origin":
        return f"redirects to another host ({_clip(f.url, 120)}), not followed"
    if f.resp is None:
        return {"bad_redirect": "bad redirect", "redirects": "too many redirects"}.get(f.error, "unreachable")
    return ""


def _robots_body(f: _Fetch) -> tuple[str | None, str]:
    """robots.txt as RFC 9309 reads it: (body, '') for HTTP 200; ('', 'HTTP 404') for a 4xx answer, which
    means no rules; (None, why) when it couldn't be read (5xx, network error, timeout, a redirect off the
    origin), which means every path counts as disallowed."""
    why = _unfetched(f)
    if why or f.resp is None:
        return None, why or "unreachable"
    code = f.resp.status_code
    if 400 <= code < 500:
        return "", f"HTTP {code}"
    if code != 200:
        return None, f"HTTP {code}"
    body = _text(f, "utf-8").removeprefix("\ufeff")
    if f.too_big:  # never parse a rule cut in half
        body = body[:body.rfind("\n") + 1]
    return body, ""


# --- Who may be checked, and how -----------------------------------------------------------------


@dataclass
class Permit:
    """`authorise`'s answer: whether preflight may check a URL, and under which rules."""
    ok: bool
    why: str = ""             # why not
    refused: str = ""         # "usable", "private", "robots", "paths" or "window"
    unverified: bool = False  # a public site nobody authorised: read-only rules, traffic always labelled
    scope: Scope | None = None
    allow_internal: bool = False


def read_robots(origin: str, allow_internal: bool = False) -> tuple[list[tuple[bool, str]] | None, str]:
    """(rules, note): robots.txt rules for AX Launchpad, read like every preflight request (labelled,
    pinned, within REQUEST_BUDGET_S). rules is None when robots.txt can't be read: then every page counts
    as disallowed (RFC 9309)."""
    route, why = _route(origin, allow_internal)
    if route is not None:
        c = _Client(origin, True, time.monotonic() + REQUEST_BUDGET_S, None, route)
        try:
            body, why = _robots_body(c.fetch(origin + "/robots.txt", MAX_ROBOTS_BYTES, "text/plain"))
        finally:
            c.close()
        if body is not None:
            rules = parse_robots(body)
            return rules, (f"robots.txt not found ({why}): no rules" if why else f"robots.txt: {len(rules)} rule(s) apply")
    return None, f"robots.txt could not be read ({why}), so every page counts as disallowed"


def authorise(t: Target, url: str, allowlist: list[str]) -> Permit:
    """Whether preflight may check `url` on target `t`, and under which rules (the CLI and the web API ask
    the same question). An authorised target keeps its scope: its authorised paths and test windows. A
    public site nobody authorised may be checked read-only unless strict mode is on: traffic labelled, and
    its robots.txt rules for AX Launchpad apply to every URL fetched. Internal hosts need the allowlist.
    May read robots.txt, so call it off the event loop."""
    from . import verification as v

    ok, why = v.is_target_usable(t, allowlist, read_only=True)
    if not ok:
        return Permit(False, why, "usable")
    unverified = why.startswith("read-only")
    host = v.host_of(t.origin)
    allow_internal = v.is_loopback_host(host) or v.origin_allowlisted(t.origin, allowlist)
    if not allow_internal and v.is_private_host(host):
        return Permit(False, f"{host} resolves to a private address; ask an admin to allowlist it", "private")
    try:
        target = httpx.URL(url)
    except (httpx.InvalidURL, ValueError) as e:
        return Permit(False, f"not a URL preflight can fetch ({e})", "usable")
    page = target.raw_path.decode("ascii")  # as it will be requested (dot segments resolved), with the query
    check = t.origin + page
    if unverified:
        rules, note = read_robots(t.origin, allow_internal)
        if rules is None:
            return Permit(False, note, "robots")
        scope = Scope(origin=t.origin, read_only=True, robots_rules=rules)
        if not scope.allows_url(check):
            return Permit(False, f"robots.txt disallows {page} for AX Launchpad, and this site isn't verified",
                          "robots")
    else:
        scope = v.scope_for_target(t)
        if not scope.in_test_window():
            return Permit(False, f"outside the test windows declared for {t.origin} "
                                 f"({', '.join(scope.test_windows)})", "window")
        if not scope.allows_url(check):
            return Permit(False, f"{urlsplit(check).path} is outside the paths {t.origin} is authorised for "
                                 f"({', '.join(scope.allowed_paths[:10])})", "paths")
    return Permit(True, "", "", unverified, scope, allow_internal)


def run_preflight(url: str, identify: bool = True, *, scope: Scope | None = None,
                  allow_internal: bool | None = None) -> PreflightReport:
    """The checks, within TOTAL_BUDGET_S. `scope` (from `authorise`) says what may be fetched: the URL, every
    redirect hop and every file read is checked against it, and what it rules out is reported as not
    fetched. Connections go only to the host's addresses as resolved here: public ones, unless
    `allow_internal` (default: only for loopback hosts)."""
    origin = origin_of(url)
    rep = PreflightReport(url=clean_text(url))
    start = time.monotonic()
    if allow_internal is None:
        allow_internal = is_loopback_host(urlsplit(origin).hostname or "")
    route, why = _route(origin, allow_internal)
    if route is None:
        rep.add("reachable", "fail", "The start page could not be fetched", why + ".")
        return rep
    # Protocol discovery runs alongside the other checks, inside the same overall budget.
    discovery = _Discovery(origin, identify, start + min(PROTOCOL_BUDGET_S, TOTAL_BUDGET_S), scope, route)
    c = _Client(origin, identify, start + TOTAL_BUDGET_S, scope, route)
    try:
        _check(rep, c, origin, url)
    finally:
        c.close()
    _report_protocols(rep, origin, discovery.collect())
    return rep


def _start_problem(f: _Fetch, origin: str, why: str) -> str:
    if f.error in ("robots", "scope"):
        path = _clip(urlsplit(f.url).path or "/", 120)
        rule = ("robots.txt disallows it for AX Launchpad, and this site isn't verified" if f.error == "robots"
                else "it is outside the paths this site is authorised for")
        return f"{f'It redirects to {path}; ' if f.redirected else f'{path}: '}{rule}, so preflight doesn't load it."
    if f.error == "off_origin":
        return f"It redirects off {origin} ({_clip(f.url, 200)}); preflight reads only that origin."
    if why == "timed out":
        return f"It didn't arrive within preflight's time limit ({REQUEST_BUDGET_S:.0f} s a request)."
    return f"{why[:1].upper()}{why[1:]}."


def _status_why(f: _Fetch) -> str:
    """For a file that is either there (200) or not (404, 410): '' when we know which, else why not."""
    why = _unfetched(f)
    if why or f.resp is None:
        return why or "unreachable"
    return "" if f.resp.status_code in (200, 404, 410) else f"HTTP {f.resp.status_code}"


def _check(rep: PreflightReport, c: _Client, origin: str, url: str) -> None:
    # 1) The start page, fetched as an identified, plain HTTP client. One cut off by the time limit is a
    # failure to fetch, never a page with little text.
    f = c.fetch(url)
    why = _unfetched(f)
    if why or f.resp is None:
        rep.add("reachable", "fail", "The start page could not be fetched", _start_problem(f, origin, why))
        return
    resp, final, doc = f.resp, f.url, _text(f)
    vendors = _vendors(resp)
    is_html = "html" in resp.headers.get("content-type", "html")
    text, jsonld, meta_directives = scan_html(doc) if is_html else ("", [], [])
    challenged = resp.status_code in (401, 403, 429, 503) or any(m in text.lower()[:5000] for m in CHALLENGE_MARKERS)
    if challenged:
        rep.add("bot_challenge", "fail", f"An identified HTTP client was blocked or challenged (HTTP {resp.status_code})",
                ("Bot management seen: " + ", ".join(vendors) + ". ") if vendors else "",
                fix="Decide how customer-authorised agents should be treated. Prefer verifiable agent identity "
                    "(signed requests such as Web Bot Auth) and allowlists over blanket blocks; run `axl run` with "
                    "computer-use agents to see what real agents meet.")
    else:
        rep.add("reachable", "pass", f"Start page reachable (HTTP {resp.status_code})", final)
        if vendors:
            rep.add("bot_management", "info", "Bot management detected: " + ", ".join(vendors),
                    "Not blocked on this request. Agents with browser-like fingerprints may be treated differently; "
                    "journeys will show it.")

    # 2) Content without JavaScript (simple fetchers and many AI search tools don't run JS).
    if not challenged:
        words = len(text.split())
        if words < 60:
            rep.add("no_js_content", "fail", f"Almost no text without JavaScript ({words} words)",
                    "Agents that fetch pages without running JavaScript see an empty page.",
                    fix="Server-render the key content (product names, prices, fees, hours, contact paths), "
                        "or provide a static fallback.")
        else:
            rep.add("no_js_content", "pass", f"Page has readable text without JavaScript ({words} words)")

    # 3) Directives that tell AI systems to stay away.
    directives = list(meta_directives)
    directives += [v.strip().lower()[:200] for v in resp.headers.get_list("x-robots-tag")[:20]]
    noai = [d for d in directives if any(t in d for t in ("noai", "noimageai", "noindex", "nosnippet"))]
    if noai:
        rep.add("robots_directives", "warn", "Page carries restrictive robots directives", "; ".join(noai)[:200],
                fix="Make sure 'noindex/nosnippet/noai' is intended on customer-facing product pages.")

    # 4) Structured data.
    types = _jsonld_types(jsonld)
    if types:
        rep.add("structured_data", "pass", "Structured data found", ", ".join(types[:12]))
    else:
        rep.add("structured_data", "warn", "No structured data (JSON-LD) on the start page",
                "Agents then rely on page text alone for names, prices and contact details.",
                fix="Add schema.org JSON-LD for your organisation and key products: for example Organization or "
                    "LocalBusiness, Product with an Offer, and FAQPage (banks: BankOrCreditUnion and "
                    "FinancialProduct; insurers: InsuranceAgency).")

    # 5) robots.txt per AI agent. RFC 9309: a 4xx answer means no rules; one that can't be read (5xx,
    # timeout, network error) means everything is disallowed, so it is never reported as "all allowed".
    robots_txt, why = _robots_body(c.fetch(origin + "/robots.txt", MAX_ROBOTS_BYTES, "text/plain"))
    sitemaps: list[str] = []
    if robots_txt is None:
        if why.startswith("HTTP 5"):
            rep.add("robots_txt", "warn", f"robots.txt couldn't be read ({why})",
                    "Crawlers that follow RFC 9309 treat the whole site as disallowed while robots.txt answers "
                    "with a server error, so whether AI agents may read this page couldn't be checked.",
                    fix="Serve robots.txt with HTTP 200, or 404 if you have no rules.")
        else:
            rep.add("robots_txt", "info", f"robots.txt couldn't be checked ({why})",
                    "So preflight can't say which AI agents it allows.")
    elif why:  # a 4xx answer
        rep.robots = analyse_robots(None, final)
        rep.add("robots_txt", "info", "No robots.txt" if why in ("HTTP 404", "HTTP 410") else f"robots.txt answered {why}",
                "All crawlers and agents are allowed by default (RFC 9309 treats a 4xx answer as no rules).")
    else:
        rep.robots = analyse_robots(robots_txt, final)
        blocked_users = [r["agent"] for r in rep.robots if not r["allowed"] and r["kind"] == "acts_for_user"]
        blocked_other = [r["agent"] for r in rep.robots if not r["allowed"] and r["kind"] != "acts_for_user"]
        if blocked_users:
            rep.add("robots_agents", "warn",
                    "robots.txt disallows agents that act for customers: " + ", ".join(blocked_users),
                    "Operators that honour robots.txt for user-initiated fetches won't read this page when a "
                    "customer asks. Computer-use agents drive a real browser and aren't governed by robots.txt.",
                    fix="Allow user-initiated agents on public product and help pages, even if you block "
                        "training crawlers.")
        else:
            rep.add("robots_agents", "pass", "robots.txt lets customer-initiated AI agents read the start page")
        if blocked_other:
            rep.add("robots_crawlers", "info",
                    "robots.txt disallows AI search/training crawlers: " + ", ".join(blocked_other),
                    "A content-licensing choice; it can reduce how often AI search cites your pages.")
        for ln in robots_txt.splitlines():
            if ln.strip().lower().startswith("sitemap:"):
                try:  # relative Sitemap lines are common; resolve them against the origin
                    sitemaps.append(urljoin(origin + "/", ln.split(":", 1)[1].strip()))
                except ValueError:
                    continue

    # 6) Sitemap and llms.txt (discoverability). Only a 404 or 410 means "none"; anything else that isn't
    # an answer (blocked, a server error, a timeout, ruled out by the scope) means it couldn't be checked.
    sm_url = next((s for s in sitemaps if _same_origin(s, origin)), origin + "/sitemap.xml")
    sm_path = _clip(urlsplit(sm_url).path, 120)
    s = c.fetch(sm_url, MAX_PROTOCOL_BODY)
    if why := _status_why(s):
        rep.add("sitemap", "info", f"Sitemap couldn't be checked ({why})", sm_path)
    elif s.resp is not None and s.resp.status_code == 200:
        rep.add("sitemap", "pass", "Sitemap found", sm_path)
    else:
        rep.add("sitemap", "info", "No sitemap found", "Agents and AI search discover pages through links only.")
    lf = c.fetch(origin + "/llms.txt")
    l_body = _text(lf) if lf.resp is not None and lf.resp.status_code == 200 else ""
    if why := _status_why(lf):
        rep.add("llms_txt", "info", f"llms.txt couldn't be checked ({why})")
    elif l_body.strip() and "<html" not in l_body[:500].lower():
        rep.add("llms_txt", "pass", "llms.txt found", f"{len(l_body.splitlines())} lines")
    else:
        rep.add("llms_txt", "info", "No llms.txt",
                "An emerging, optional convention: a plain-text guide to your site for language models.")


# --- Agent-protocol discovery -------------------------------------------------------------------
# Well-known documents through which an agent may skip the browser path (specs as of December 2026):
#   Poppy (Personal Agent Protocol) 1.0   https://personalagentprotocol.org/docs/1.0/spec (section 3)
#   A2A agent card, 1.0 and 0.3 shapes    https://a2a-protocol.org/latest/specification/ (4.4.1, 8.2)
#   AI Catalog 0.9, a release candidate   https://github.com/Agent-Card/ai-catalog. MCP Server Cards
#       (SEP-2127) use it for domain-level discovery; MCP itself defines no well-known path.
#   UCP business profile                  https://ucp.dev/specification/overview/
#   Web Bot Auth key directory            draft-ietf-webbotauth-httpsig-protocol-01 (section 5.5)
# Each is read once, on the origin only, within the preflight budget and size caps. No URL inside a
# document is ever fetched. We check shape and required fields; each protocol's own validator goes
# further. Every result is info: none of these documents is required.

_MAJOR_MINOR_RE = re.compile(r"\d{1,4}\.\d{1,4}")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
MAX_PROBLEMS = 6    # problems listed per malformed document
MAX_ITEMS = 200     # list entries checked per document
MCP_CARD_TYPE = "application/mcp-server-card+json"
A2A_CARD_TYPE = "application/a2a-agent-card+json"
WBA_MEDIA_TYPE = "application/http-message-signatures-directory+json"
POPPY_NOTE = ("Personal agents may sign in through Poppy delegation instead of your login form. Agent Test "
              "Lab tests the browser path; test Poppy with Sierra's validator or Auth0's tools.")
POPPY_TOOLS = ("Sierra's validator: personalagentprotocol.org/kit/company. Auth0: "
               "`auth0 poppy doctor {domain}`.")  # {domain}: the host preflight checked

Check = tuple[list[str], str, str]  # (problems, title, detail): title and detail are used when no problems


def _clip(value: str, limit: int = 80) -> str:
    """Site text for a one-line title or detail: no control, format (zero-width, bidi) or surrogate
    characters (clean_text), bounded length. Rich markup stays as data; the CLI escapes it, as it does
    for structured data types."""
    cap = limit * 4 + 64  # clean only what can be shown
    s = " ".join(clean_text(value[:cap]).split())
    return s[:limit] + ("…" if len(s) > limit or len(value) > cap else "")


def _strict_json(body: bytes) -> tuple[object, list[str]]:
    """Parse a document as the agents it is for do (RFC 8259, JSON.parse): UTF-8 only (a leading BOM is
    ignored), no NaN or Infinity. Returns (document, problems), where a key repeated in one object is a
    problem. Raises ValueError, saying why, for a document those readers reject."""
    if body[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\x00" in body[:4]:
        raise ValueError("it is UTF-16 or UTF-32 encoded; JSON documents must be UTF-8")
    try:
        text = body.decode("utf-8").removeprefix("\ufeff")
    except UnicodeDecodeError:
        raise ValueError("it is not valid UTF-8; JSON documents must be UTF-8") from None
    repeated: list[str] = []

    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        obj: dict[str, object] = {}
        for k, v in items:
            if k in obj and len(repeated) < 3:
                repeated.append(k)
            obj[k] = v
        return obj

    def constant(name: str) -> object:
        raise ValueError(f"it uses {name}, which JSON doesn't allow")

    try:
        doc = json.loads(text, object_pairs_hook=pairs, parse_constant=constant)
    except RecursionError:  # absurd nesting
        raise ValueError("it is not valid JSON") from None
    except ValueError as e:  # bad JSON, or numbers too long to convert
        raise ValueError(str(e) if str(e).startswith("it uses ") else "it is not valid JSON") from None
    return doc, [f"the key '{_clip(k, 40)}' appears twice in one object, so readers may take either value"
                 for k in repeated]


def _plain_http(f: _Fetch, rule: str) -> str:
    """A note for a document served over plain HTTP, which the protocol's readers reject."""
    return f" Served over plain HTTP here; {rule}." if f.url[:5].lower() == "http:" else ""


def _is_str(v: object) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _is_https(v: object) -> bool:
    return isinstance(v, str) and len(v) > 8 and v[:8].lower() == "https://"


def _str_list(v: object) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def _need(obj: object, where: str, names: tuple[str, ...], urls: tuple[str, ...] = ()) -> list[str]:
    """Problems with one JSON object's required string members and https URL members."""
    if not isinstance(obj, dict):
        return [f"{where or 'the document'} is " + ("missing" if obj is None else "not an object")]
    out = []
    for n in names:
        if not _is_str(obj.get(n)):
            out.append(f"{where + '.' if where else ''}{n} is " + ("missing" if n not in obj else "not a non-empty string"))
    for n in urls:
        if not _is_https(obj.get(n)):
            out.append(f"{where + '.' if where else ''}{n} is " + ("missing" if n not in obj else "not an https URL"))
    return out


def _served_host(url: str) -> str:
    """The host a Poppy document must name: the host, with its port when that isn't 443."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if ":" in host:
        host = f"[{host}]"
    return host + (f":{parts.port}" if parts.port and parts.port != 443 else "")


def _poppy(doc: object, f: _Fetch) -> Check:
    if not isinstance(doc, dict):
        return ["the document is not a JSON object"], "", ""
    p: list[str] = []
    ver = doc.get("protocol_version")
    if not (isinstance(ver, str) and _MAJOR_MINOR_RE.fullmatch(ver)):
        p.append('protocol_version is missing or not "major.minor" (this version is "1.0")')
    org = doc.get("organization")
    p += _need(org, "organization", ("name", "domain"))
    host = _served_host(f.url)
    if isinstance(org, dict):
        dom = org.get("domain")
        if _is_str(dom) and dom.lower() != host:
            p.append(f"organization.domain is '{_clip(dom)}' but {host} serves the document; personal agents "
                     "ignore a document that speaks for another domain")
        if "logo_uri" in org and not _is_https(org["logo_uri"]):
            p.append("organization.logo_uri is not an https URL")
    if not any(k in doc for k in ("agent", "apis", "web")):
        p.append("none of agent, apis or web is present; at least one is required")
    if "agent" in doc:
        protocols = doc["agent"].get("protocols") if isinstance(doc["agent"], dict) else None
        if not isinstance(protocols, list):
            p.append("agent.protocols is missing or not a list")
        else:
            for i, item in enumerate(protocols[:MAX_ITEMS]):
                p += _need(item, f"agent.protocols[{i}]", ("type", "description"), ("endpoint",))
    if "apis" in doc:
        if not isinstance(doc["apis"], list):
            p.append("apis is not a list")
        else:
            for i, item in enumerate(doc["apis"][:MAX_ITEMS]):
                p += _need(item, f"apis[{i}]", ("type", "description"), ("url",))
    web = doc.get("web")
    if "web" in doc:
        if not isinstance(web, dict):
            p.append("web is not an object")
        else:
            if "browser_session_endpoint" in web and not _is_https(web["browser_session_endpoint"]):
                p.append("web.browser_session_endpoint is not an https URL")
            p += [f"web.{k} is not true or false" for k in ("disabled", "unscoped")
                  if k in web and not isinstance(web[k], bool)]
    auth = doc.get("auth")
    if "auth" in doc:
        if not isinstance(auth, dict):
            p.append("auth is not an object")
        else:
            if "issuer" in auth and not _is_https(auth["issuer"]):
                p.append("auth.issuer is not an https URL")
            if "disabled" in auth and not isinstance(auth["disabled"], bool):
                p.append("auth.disabled is not true or false")
            p += [f"auth.{k} is not an object" for k in ("scopes", "scope_hints")
                  if k in auth and not isinstance(auth[k], dict)]
    if "tasks" in doc:
        p += _need(doc["tasks"], "tasks", (), ("endpoint",))
    versions = doc.get("supported_versions")
    if "supported_versions" in doc and not (isinstance(versions, dict) and all(map(_is_https, versions.values()))):
        p.append("supported_versions is not a map of versions to https URLs")
    final = urlsplit(f.url)
    if final.path != "/.well-known/poppy.json" or final.query:
        p.append(f"it redirects to {_clip(final.path + ('?' + final.query if final.query else ''))}; personal "
                 "agents use the document only when the final URL's path is exactly /.well-known/poppy.json, "
                 "with no query")
    if p:
        return p, "", ""
    offers = ["an agent"] if "agent" in doc else []
    if isinstance(doc.get("apis"), list):
        kinds = sorted({_clip(a["type"], 20) for a in doc["apis"][:MAX_ITEMS] if isinstance(a, dict)})
        offers.append(f"{len(doc['apis'])} API(s)" + (f" ({', '.join(kinds[:5])})" if kinds else ""))
    if isinstance(web, dict) and web.get("disabled") is not True:
        offers.append("the website")
    if isinstance(auth, dict) and auth.get("disabled") is True:
        lead = ("Personal agents may use what this document offers instead of your pages; sign-in delegation "
                "is turned off (auth.disabled). AX Launchpad tests the browser path; test Poppy with Sierra's "
                "validator or Auth0's tools.")
    else:
        lead = POPPY_NOTE
    plain = _plain_http(f, "personal agents read it only over HTTPS")
    return [], f"Poppy discovery document found: {_clip(org['name'], 60)}", (
        f"{lead} Version {ver}; offers {', '.join(offers) or 'nothing usable'}.{plain} "
        + POPPY_TOOLS.format(domain=host))


def _a2a(doc: object, f: _Fetch) -> Check:
    if not isinstance(doc, dict):
        return ["the document is not a JSON object"], "", ""
    p = _need(doc, "", ("name", "description", "version"))
    if not isinstance(doc.get("capabilities"), dict):
        p.append("capabilities is missing or not an object")
    p += [f"{k} is missing or not a list of media types" for k in ("defaultInputModes", "defaultOutputModes")
          if not _str_list(doc.get(k))]
    skills = doc.get("skills")
    if not isinstance(skills, list):
        p.append("skills is missing or not a list")
    else:
        for i, s in enumerate(skills[:MAX_ITEMS]):
            p += _need(s, f"skills[{i}]", ("id", "name", "description"))
            if isinstance(s, dict) and not _str_list(s.get("tags")):
                p.append(f"skills[{i}].tags is missing or not a list of strings")
    shape = ""
    if "supportedInterfaces" in doc:  # A2A 1.0
        shape = "A2A 1.0"
        interfaces = doc["supportedInterfaces"]
        if not (isinstance(interfaces, list) and interfaces):
            p.append("supportedInterfaces is empty or not a list")
        else:
            for i, it in enumerate(interfaces[:MAX_ITEMS]):
                p += _need(it, f"supportedInterfaces[{i}]", ("url", "protocolBinding", "protocolVersion"))
    elif "url" in doc:  # A2A 0.3
        shape = "A2A 0.3"
        p += _need(doc, "", ("url", "protocolVersion"))
    else:
        p.append("neither supportedInterfaces (A2A 1.0) nor url (A2A 0.3) is present")
    if p or not isinstance(skills, list):
        return p, "", ""
    return [], f"A2A agent card found: {_clip(doc['name'], 60)}", (
        "Agents that speak A2A may talk to this agent instead of using your pages. AX Launchpad tests the "
        f"browser path; it doesn't call the agent. {shape} card, {len(skills)} skill(s)."
        + _plain_http(f, "A2A requires HTTPS in production"))


def _ai_catalog(doc: object, f: _Fetch) -> Check:
    if not isinstance(doc, dict):
        return ["the document is not a JSON object"], "", ""
    p = []
    spec = doc.get("specVersion")
    if not (isinstance(spec, str) and _MAJOR_MINOR_RE.fullmatch(spec)):
        p.append('specVersion is missing or not "major.minor"')
    entries = doc.get("entries")
    if not isinstance(entries, list):
        p.append("entries is missing or not a list")
    else:
        for i, e in enumerate(entries[:MAX_ITEMS]):
            p += _need(e, f"entries[{i}]", ("identifier", "type"))
            if isinstance(e, dict) and ("url" in e) == ("data" in e):
                p.append(f"entries[{i}] needs exactly one of url or data")
    if p or not isinstance(entries, list):
        return p, "", ""
    kinds = [e.get("type") for e in entries if isinstance(e, dict)]
    mcp, a2a = kinds.count(MCP_CARD_TYPE), kinds.count(A2A_CARD_TYPE)
    return [], f"AI Catalog found: {len(entries)} entr{'y' if len(entries) == 1 else 'ies'} ({mcp} MCP server(s), {a2a} A2A agent(s))", (
        "Agents may connect to the MCP servers and agents it lists instead of using your pages. AX Launchpad "
        "tests the browser path; it doesn't fetch or call them. The AI Catalog format is a v0.9 release "
        "candidate.")


def _ucp(doc: object, f: _Fetch) -> Check:
    if not isinstance(doc, dict):
        return ["the document is not a JSON object"], "", ""
    ucp = doc.get("ucp")
    p = [] if isinstance(ucp, dict) else ["ucp is missing or not an object"]
    if isinstance(ucp, dict):
        if not (isinstance(ucp.get("version"), str) and _DATE_RE.fullmatch(ucp["version"])):
            p.append("ucp.version is missing or not a YYYY-MM-DD date")
        p += [f"ucp.{k} is missing or not an object (it must be present even when empty)"
              for k in ("services", "payment_handlers") if not isinstance(ucp.get(k), dict)]
        if "capabilities" in ucp and not isinstance(ucp["capabilities"], dict):
            p.append("ucp.capabilities is not an object")
    if "keys" in doc and not isinstance(doc["keys"], list):
        p.append("keys is not a list (a JSON Web Key Set)")
    if f.redirected:
        p.append("it is served through a redirect; UCP profile endpoints must not redirect")
    if p or not isinstance(ucp, dict):
        return p, "", ""
    services = sorted(_clip(k, 40) for k in ucp["services"])
    return [], f"UCP business profile found (version {ucp['version']})", (
        "Shopping agents may check out through UCP instead of your cart and checkout pages. AX Launchpad "
        "tests the browser path; it doesn't call UCP services. "
        + (f"Services: {', '.join(services[:5])}." if services else "It lists no services.")
        + _plain_http(f, "UCP profiles must be served over HTTPS, and agents reject one that isn't"))


def _web_bot_auth(doc: object, f: _Fetch) -> Check:
    if not isinstance(doc, dict):
        return ["the document is not a JSON object"], "", ""
    keys = doc.get("keys")
    if not (isinstance(keys, list) and keys):
        return ["keys is missing or empty; the directory must be a JSON Web Key Set"], "", ""
    p = [f"keys[{i}] has no kty" for i, k in enumerate(keys[:MAX_ITEMS])
         if not (isinstance(k, dict) and _is_str(k.get("kty")))]
    if p:
        return p, "", ""
    return [], f"Web Bot Auth key directory found ({len(keys)} key(s))", (
        "This origin publishes keys for signing HTTP requests, which is what an agent or bot operator does. "
        "A site doesn't need one to verify signed agents; it matters only if your own agents sign requests."
        + _plain_http(f, "the directory must be served over HTTPS"))


@dataclass(frozen=True)
class _Protocol:
    check: str
    name: str
    path: str
    accept: str
    validate: Callable[[object, _Fetch], Check]
    media_type: str | None = None  # set when the spec requires an exact media type
    hint: str = ""                 # added to a malformed finding


PROTOCOLS: list[_Protocol] = [
    _Protocol("poppy", "Poppy discovery document", "/.well-known/poppy.json", "application/json", _poppy,
              hint="Personal agents skip a company whose discovery files don't check out. " + POPPY_TOOLS),
    _Protocol("a2a_agent_card", "A2A agent card", "/.well-known/agent-card.json", "application/json", _a2a),
    _Protocol("ai_catalog", "AI Catalog", "/.well-known/ai-catalog.json",
              "application/ai-catalog+json, application/json;q=0.9", _ai_catalog),
    _Protocol("ucp_profile", "UCP business profile", "/.well-known/ucp", "application/json", _ucp),
    _Protocol("web_bot_auth", "Web Bot Auth key directory", "/.well-known/http-message-signatures-directory",
              f"{WBA_MEDIA_TYPE}, application/json;q=0.9", _web_bot_auth, media_type=WBA_MEDIA_TYPE),
]


class _Discovery:
    """Fetches the protocol documents concurrently (one thread and client each) while the other checks
    run. No wait in a fetch outlasts the deadline (see _Guard), so the threads end with it, and a site
    whose well-known URLs hang or drip can't hold up the report or leave threads behind."""

    def __init__(self, origin: str, identify: bool, deadline: float, scope: Scope | None, route: _Route) -> None:
        self.deadline = deadline
        self.results: dict[str, _Fetch] = {}
        self.lock = threading.Lock()
        self.threads = []
        for proto in PROTOCOLS:  # clients are built here, so config is read on one thread
            client = _Client(origin, identify, deadline, scope, route)
            t = threading.Thread(target=self._fetch, args=(proto, client, origin),
                                 name=f"axl-preflight-{proto.check}", daemon=True)
            t.start()
            self.threads.append(t)

    def _fetch(self, proto: _Protocol, client: _Client, origin: str) -> None:
        try:
            result = client.fetch(origin + proto.path, MAX_PROTOCOL_BODY, proto.accept)
        except Exception:  # noqa: BLE001 - a discovery thread must not die loudly; reported as unreachable
            result = _Fetch(None, origin + proto.path, error="network")
        finally:
            client.close()
        with self.lock:
            self.results[proto.check] = result

    def collect(self) -> dict[str, _Fetch]:
        """What arrived by the deadline; a protocol missing from the result timed out. Waits a moment past
        the deadline, so threads whose last wait just ran out finish and say so."""
        end = self.deadline + 0.5
        for t in self.threads:
            t.join(max(0.0, end - time.monotonic()))
        with self.lock:
            return dict(self.results)


def _media_type(resp: httpx.Response) -> str:
    return resp.headers.get("content-type", "").split(";")[0].strip().lower()


def _assess(proto: _Protocol, f: _Fetch | None, origin: str) -> Finding | str:
    """A finding when the document is there (valid, malformed or redirected away); otherwise a few words
    on why not, for the summary line: "not found" only for a 404 or 410 (or an HTML catch-all page),
    never for an answer that couldn't be checked (blocked, a server error, a timeout, not fetched)."""
    if f is None:
        return "timed out"
    if f.error == "off_origin":
        return Finding(proto.check, "info", f"{proto.name}: {proto.path} redirects to another host, not followed",
                       f"Preflight reads only {origin}; the redirect goes to {_clip(f.url, 200)}. Check the "
                       "document there with the protocol's own tools.")
    why = _unfetched(f)
    if why or f.resp is None:
        return why or "unreachable"
    if f.resp.status_code in (404, 410):
        return "not found"
    if f.resp.status_code != 200:
        return f"HTTP {f.resp.status_code}"
    head = f.body[:64].removeprefix(b"\xef\xbb\xbf").lstrip()
    if not head or head.startswith(b"<"):  # empty, or the HTML page a catch-all route serves: not published
        return "not found"

    def malformed(problems: list[str]) -> Finding:
        more = len(problems) - MAX_PROBLEMS
        detail = "; ".join(problems[:MAX_PROBLEMS]) + (f"; and {more} more" if more > 0 else "") + "."
        return Finding(proto.check, "info", f"{proto.name} at {proto.path} is malformed",
                       detail + (" " + proto.hint.format(domain=_served_host(origin)) if proto.hint else ""))

    if f.too_big:
        return malformed([f"it is larger than {MAX_PROTOCOL_BODY // 1000} KB, so it was not parsed"])
    problems = []
    mt = _media_type(f.resp)
    if proto.media_type and mt != proto.media_type:
        problems.append(f"it is served as {_clip(mt, 60) or 'no Content-Type'}; the protocol requires "
                        f"{proto.media_type}")
    elif not proto.media_type and mt and "json" not in mt:
        problems.append(f"it is served as {_clip(mt, 60)}, not a JSON media type")
    try:
        doc, repeated = _strict_json(f.body)
    except ValueError as e:  # not UTF-8, not JSON, NaN or Infinity, absurd nesting or numbers
        return malformed([*problems, str(e)])
    shape, title, detail = proto.validate(doc, f)
    if problems or shape or repeated:
        return malformed(problems + shape + repeated)
    return Finding(proto.check, "info", title, detail)


def _report_protocols(rep: PreflightReport, origin: str, fetched: dict[str, _Fetch]) -> None:
    rows, missing = [], 0
    for proto in PROTOCOLS:
        result = _assess(proto, fetched.get(proto.check), origin)
        if isinstance(result, Finding):
            rep.findings.append(result)
        else:
            rows.append(f"{proto.path} {result}")
            missing += result == "not found"
    if not rows:
        return
    unchecked = len(rows) - missing
    found = len(rows) < len(PROTOCOLS)
    what = "other agent protocol documents" if found else "agent protocol documents"
    every = "" if found else " (Poppy, A2A, AI Catalog, UCP, Web Bot Auth)"
    if not unchecked:  # only then is "no documents" a finding: every other answer was a 404 or 410
        title = f"No {what}{every}"
    elif missing:
        title = f"No {what} found; {unchecked} couldn't be checked"
    else:
        title = f"{what[0].upper()}{what[1:]} couldn't be checked{every}"
    rep.add("agent_protocols", "info", title, "; ".join(rows))
