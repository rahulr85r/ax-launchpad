# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json

import pytest
from conftest import serve_app


def test_robots_rules_per_agent():
    from axlaunchpad.preflight import analyse_robots

    robots = "User-agent: GPTBot\nDisallow: /\n\nUser-agent: ChatGPT-User\nDisallow: /accounts\n\nUser-agent: *\nAllow: /\n"
    rows = {r["agent"]: r["allowed"] for r in analyse_robots(robots, "https://bank.example/accounts/1")}
    assert rows["GPTBot"] is False and rows["ChatGPT-User"] is False and rows["Claude-User"] is True
    rows = {r["agent"]: r["allowed"] for r in analyse_robots(robots, "https://bank.example/savings")}
    assert rows["ChatGPT-User"] is True and rows["GPTBot"] is False
    assert all(r["allowed"] for r in analyse_robots(None, "https://bank.example/"))


def test_preflight_against_demobank(axl_env, demobank):
    from axlaunchpad.preflight import run_preflight

    rep = run_preflight(demobank + "/")
    by = {f.check: f for f in rep.findings}
    assert by["reachable"].status == "pass"
    assert by["no_js_content"].status == "pass"
    assert {"structured_data", "sitemap", "llms_txt"} <= by.keys()
    assert len(rep.robots) >= 10


@pytest.fixture()
def hostile_site():
    from starlette.applications import Starlette
    from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse
    from starlette.routing import Route

    async def home(request):
        return HTMLResponse("<html><body><h1>Checking your browser</h1>Please complete the CAPTCHA</body></html>",
                            status_code=403, headers={"set-cookie": "_abck=abc; Path=/"})

    async def spa(request):
        return HTMLResponse('<html><head><meta name="robots" content="noindex, nosnippet"></head>'
                            '<body><div id="root"></div><script src="/app.js"></script></body></html>')

    async def robots(request):
        return PlainTextResponse("User-agent: Claude-User\nDisallow: /\n\nUser-agent: *\nAllow: /\n")

    async def away(request):
        return RedirectResponse("http://169.254.169.254/latest/meta-data/")

    yield from serve_app(Starlette(routes=[Route("/", home), Route("/spa", spa), Route("/robots.txt", robots),
                                           Route("/away", away)]))


def test_preflight_flags_challenges_spas_and_blocked_agents(axl_env, hostile_site):
    from axlaunchpad.preflight import run_preflight

    rep = run_preflight(hostile_site + "/")
    f = next(f for f in rep.findings if f.check == "bot_challenge")
    assert f.status == "fail" and "Akamai" in f.detail

    rep = run_preflight(hostile_site + "/spa")
    by = {f.check: f for f in rep.findings}
    assert by["no_js_content"].status == "fail"
    assert by["robots_directives"].status == "warn"
    assert by["robots_agents"].status == "warn" and "Claude-User" in by["robots_agents"].title
    assert rep.worst == "fail"

    rep = run_preflight(hostile_site + "/away")  # never follows a redirect off the origin
    assert rep.findings[0].check == "reachable" and rep.findings[0].status == "fail"


@pytest.fixture()
def tricky_site():
    import json

    from starlette.applications import Starlette
    from starlette.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
    from starlette.routing import Route

    words = " ".join(["rate"] * 80)
    ld = json.dumps({"@type": ["BankOrCreditUnion", "[bold]Forged[/bold] </x>"], "name": "x"})

    async def home(request):
        return HTMLResponse(f'<html><head><meta content="noai, noimageai" name="robots">'
                            f'<script type="application/ld+json">{ld}</script></head><body><p>{words}</p></body></html>')

    async def robots(request):  # a relative Sitemap line, and one that is not a URL at all
        return PlainTextResponse("User-agent: *\nAllow: /\nSitemap: /maps/site.xml\nSitemap: http://[::1\n")

    async def sitemap(request):
        return Response("<urlset/>", media_type="application/xml")

    async def ftp(request):
        return RedirectResponse("ftp://files.example/")

    async def badport(request):
        return RedirectResponse("http://127.0.0.1:99999/")

    yield from serve_app(Starlette(routes=[Route("/", home), Route("/robots.txt", robots),
                                           Route("/maps/site.xml", sitemap), Route("/ftp", ftp),
                                           Route("/badport", badport)]))


def test_preflight_handles_odd_but_real_sites(axl_env, tricky_site):
    from axlaunchpad.preflight import run_preflight

    rep = run_preflight(tricky_site + "/")
    by = {f.check: f for f in rep.findings}
    assert by["sitemap"].status == "pass" and by["sitemap"].detail == "/maps/site.xml"
    assert by["robots_directives"].status == "warn" and "noai" in by["robots_directives"].detail  # reversed attrs
    assert by["structured_data"].status == "pass"
    assert "[bold]Forged[/bold] </x>" in by["structured_data"].detail  # kept as data; the CLI escapes it

    for path in ("/ftp", "/badport"):  # redirects nobody can follow are a finding, not a crash
        rep = run_preflight(tricky_site + path)
        assert rep.findings[0].check == "reachable" and rep.findings[0].status == "fail", path


@pytest.mark.parametrize("doc", [
    "<script " * 20_000,
    "<" * 300_000,
    "<!--" + "<p>" * 100_000,
    '<script type="application/ld+json">' + "[" * 200_000,
    "<meta " + 'name="robots" ' * 50_000,
])
def test_html_scan_is_linear_on_hostile_pages(doc):
    import time

    from axlaunchpad.preflight import _jsonld_types, scan_html

    t = time.perf_counter()
    _text, blocks, _directives = scan_html(doc)
    _jsonld_types(blocks)
    assert time.perf_counter() - t < 2.0


# --- Agent-protocol discovery -------------------------------------------------------------------

def _poppy_doc(domain):
    return {"protocol_version": "1.0",
            "organization": {"name": "Demo [bold]Bank[/bold]\nInc", "domain": domain,
                             "logo_uri": "https://bank.example/logo.png"},
            "auth": {"scopes": {"accounts:read": "Read balances"}, "scope_hints": {}},
            "agent": {"protocols": [{"type": "poppy", "endpoint": "https://bank.example/agent",
                                     "description": "Chat with the bank"}]},
            "apis": [{"type": "openapi", "url": "https://bank.example/openapi.json", "description": "Accounts"},
                     {"type": "mcp", "url": "https://bank.example/mcp", "description": "Tools"}],
            "web": {"browser_session_endpoint": "https://bank.example/session"}}


def _a2a_card(elsewhere, version="1.0"):
    card = {"name": "Rates helper", "description": "Answers rate questions", "version": "1.2.0",
            "capabilities": {"streaming": True}, "defaultInputModes": ["text/plain"],
            "defaultOutputModes": ["text/plain"],
            "skills": [{"id": "rates", "name": "Rates", "description": "Savings rates", "tags": ["savings"]}]}
    if version == "1.0":
        card["supportedInterfaces"] = [{"url": elsewhere + "/a2a", "protocolBinding": "JSONRPC",
                                        "protocolVersion": "1.0"}]
    else:  # the 0.3 shape: one url and protocolVersion at the top
        card.update(url=elsewhere + "/a2a", protocolVersion="0.3.0")
    return card


def _catalog(elsewhere):
    return {"specVersion": "0.9", "entries": [
        {"identifier": "urn:bank:mcp", "type": "application/mcp-server-card+json",
         "url": elsewhere + "/mcp/server-card"},
        {"identifier": "urn:bank:agent", "type": "application/a2a-agent-card+json", "url": elsewhere + "/card"},
        {"identifier": "urn:bank:inline", "type": "application/mcp-server-card+json", "data": {"name": "x"}}]}


UCP_PROFILE = {"ucp": {"version": "2026-08-25",
                       "services": {"dev.ucp.shopping": [{"version": "2026-08-25", "transport": "rest",
                                                          "endpoint": "https://shop.example/ucp"}]},
                       "payment_handlers": {}},
               "keys": []}
WBA_DIR = {"keys": [{"kty": "OKP", "crv": "Ed25519", "x": "JrQLj5P_89iXES9-vFgrIy29clF9CC_oPPsw3c5D0bs"}]}
WBA_TYPE = "application/http-message-signatures-directory+json"
PATHS = {"poppy": "/.well-known/poppy.json", "a2a_agent_card": "/.well-known/agent-card.json",
         "ai_catalog": "/.well-known/ai-catalog.json", "ucp_profile": "/.well-known/ucp",
         "web_bot_auth": "/.well-known/http-message-signatures-directory"}


def _record(hits):
    async def handler(request):
        from starlette.responses import PlainTextResponse

        hits.append(request.url.path)
        return PlainTextResponse("should never be fetched", status_code=500)
    return handler


@pytest.fixture()
def elsewhere():
    """Another origin. Nothing in preflight may ever reach it."""
    from starlette.applications import Starlette
    from starlette.routing import Route

    hits: list[str] = []
    for base in serve_app(Starlette(routes=[Route("/{path:path}", _record(hits))])):
        yield base, hits


@pytest.fixture()
def protocol_site():
    """A site whose responses each test sets: docs[path] = a function returning a Response (or a
    coroutine). Every request is logged with its identification headers."""
    import asyncio
    import inspect
    import threading
    from types import SimpleNamespace

    from starlette.applications import Starlette
    from starlette.responses import HTMLResponse, PlainTextResponse
    from starlette.routing import Route

    site = SimpleNamespace(docs={}, hits=[], release=threading.Event(), base="", domain="")
    words = " ".join(["rate"] * 80)

    async def home(request):
        return HTMLResponse(f"<html><body><p>{words}</p></body></html>")

    async def anything(request):
        site.hits.append((request.url.path, request.headers.get("ax-launchpad-run"),
                          request.headers.get("user-agent", "")))
        make = site.docs.get(request.url.path)
        if make is None:
            return PlainTextResponse("not found", status_code=404)
        r = make()
        return await r if inspect.isawaitable(r) else r

    async def hang():
        while not site.release.is_set():
            await asyncio.sleep(0.05)
        return PlainTextResponse("too late")

    site.hang = hang
    it = serve_app(Starlette(routes=[Route("/", home), Route("/{path:path}", anything)]))
    site.base = next(it)
    site.domain = site.base.removeprefix("http://")  # Poppy names the host with its non-443 port
    try:
        yield site
    finally:
        site.release.set()  # let hung handlers finish so the server can stop
        next(it, None)


def _json(doc, media_type="application/json"):
    import json

    from starlette.responses import Response

    body = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
    return lambda: Response(body, media_type=media_type)


def _protocol_findings(rep):
    return {f.check: f for f in rep.findings if f.check in PATHS or f.check == "agent_protocols"}


@pytest.mark.parametrize("a2a_version", ["1.0", "0.3"])
def test_preflight_reports_valid_agent_protocol_documents(axl_env, protocol_site, elsewhere, a2a_version):
    from axlaunchpad.preflight import POPPY_NOTE, run_preflight

    other, other_hits = elsewhere
    site = protocol_site
    site.docs.update({PATHS["poppy"]: _json(_poppy_doc(site.domain)),
                      PATHS["a2a_agent_card"]: _json(_a2a_card(other, a2a_version)),
                      PATHS["ai_catalog"]: _json(_catalog(other), "application/ai-catalog+json"),
                      PATHS["ucp_profile"]: _json(UCP_PROFILE),
                      PATHS["web_bot_auth"]: _json(WBA_DIR, WBA_TYPE)})
    rep = run_preflight(site.base + "/")
    by = _protocol_findings(rep)
    assert set(by) == set(PATHS)  # all found, so no "not found" summary line
    assert all(f.status == "info" for f in by.values())  # never a failure or a warning
    assert by["poppy"].title == "Poppy discovery document found: Demo [bold]Bank[/bold] Inc"  # one line, as data
    assert POPPY_NOTE in by["poppy"].detail and "2 API(s) (mcp, openapi)" in by["poppy"].detail
    assert f"auth0 poppy doctor {site.domain}" in by["poppy"].detail
    assert by["a2a_agent_card"].title == "A2A agent card found: Rates helper"
    assert f"A2A {a2a_version} card, 1 skill(s)" in by["a2a_agent_card"].detail
    assert by["ai_catalog"].title == "AI Catalog found: 3 entries (2 MCP server(s), 1 A2A agent(s))"
    assert by["ucp_profile"].title == "UCP business profile found (version 2026-08-25)"
    assert "dev.ucp.shopping" in by["ucp_profile"].detail
    assert by["web_bot_auth"].title == "Web Bot Auth key directory found (1 key(s))"
    for check in ("poppy", "a2a_agent_card", "ucp_profile", "web_bot_auth"):  # each requires HTTPS
        assert "Served over plain HTTP here" in by[check].detail, check
    assert other_hits == []  # URLs inside the documents are never fetched
    wk = [h for h in site.hits if h[0].startswith("/.well-known/")]
    assert {h[0] for h in wk} == set(PATHS.values())
    assert all(h[1] == "preflight" and "AXLaunchpad/" in h[2] for h in wk)  # identified like every other fetch


@pytest.mark.parametrize(("check", "doc", "media_type", "expect"), [
    ("poppy", b"{not json", "application/json", "it is not valid JSON"),
    ("poppy", {"protocol_version": "1.0", "web": {}}, "application/json", "organization is missing"),
    ("poppy", "other-domain", "application/json", "speaks for another domain"),
    ("poppy", "domain", "text/html", "served as text/html, not a JSON media type"),
    ("poppy", {"protocol_version": "one", "organization": {"name": "x", "domain": "DOMAIN"}}, "application/json",
     "none of agent, apis or web is present"),
    ("a2a_agent_card", {"name": "x", "description": "y", "version": "1", "capabilities": {},
                        "defaultInputModes": [], "defaultOutputModes": [], "url": "https://a.example",
                        "protocolVersion": "0.3.0"}, "application/json", "skills is missing"),
    ("a2a_agent_card", "no-interfaces", "application/json", "neither supportedInterfaces"),
    ("a2a_agent_card", b"[" * 100_000, "application/json", "it is not valid JSON"),  # nesting can't crash us
    ("a2a_agent_card", "huge", "application/json", "larger than 512 KB"),
    ("ai_catalog", {"specVersion": "0.9", "entries": [{"identifier": "a", "type": "t", "url": "u", "data": {}}]},
     "application/json", "needs exactly one of url or data"),
    ("ucp_profile", {"ucp": {"version": "2026-08-25", "services": {}}}, "application/json",
     "ucp.payment_handlers is missing"),
    ("web_bot_auth", WBA_DIR, "application/json", f"the protocol requires {WBA_TYPE}"),
    ("web_bot_auth", {"keys": []}, WBA_TYPE, "keys is missing or empty"),
    # What strict readers (RFC 8259, JSON.parse) reject is never "found": UTF-16/32, NaN, repeated keys.
    ("poppy", "utf-16", "application/json", "it is UTF-16 or UTF-32 encoded"),
    ("ucp_profile", json.dumps(UCP_PROFILE).encode("utf-32-le"), "application/json", "UTF-16 or UTF-32"),
    ("a2a_agent_card", b'{"name": NaN}', "application/json", "it uses NaN, which JSON doesn't allow"),
    ("ai_catalog", b'{"specVersion": "0.9", "entries": "none", "entries": []}', "application/json",
     "the key 'entries' appears twice in one object"),
    ("poppy", b"\xff\xfe{", "application/json", "it is UTF-16 or UTF-32 encoded"),
    ("poppy", b'{"protocol_version": "1.0", "x": "\xc3("}', "application/json", "it is not valid UTF-8"),
])
def test_preflight_explains_malformed_protocol_documents(axl_env, protocol_site, check, doc, media_type, expect):
    import json

    from axlaunchpad.preflight import run_preflight

    site = protocol_site
    if doc == "other-domain":
        doc = _poppy_doc("bank.example")
    elif doc == "domain":
        doc = _poppy_doc(site.domain)
    elif doc == "utf-16":
        doc = json.dumps(_poppy_doc(site.domain)).encode("utf-16")
    elif doc == "no-interfaces":
        doc = {k: v for k, v in _a2a_card("https://a.example").items() if k != "supportedInterfaces"}
    elif doc == "huge":
        doc = {**_a2a_card("https://a.example"), "padding": "x" * 600_000}
    elif isinstance(doc, dict):
        doc = json.loads(json.dumps(doc).replace("DOMAIN", site.domain))
    site.docs[PATHS[check]] = _json(doc, media_type)
    rep = run_preflight(site.base + "/")
    f = _protocol_findings(rep)[check]
    assert f.status == "info" and f.title.endswith("is malformed"), f.title
    assert expect in f.detail, f.detail
    assert "\n" not in f.title + f.detail


def test_preflight_quietly_notes_missing_protocol_documents(axl_env, protocol_site):
    from starlette.responses import HTMLResponse, PlainTextResponse, Response

    from axlaunchpad.preflight import run_preflight

    site = protocol_site
    site.docs[PATHS["poppy"]] = lambda: HTMLResponse("<!doctype html><div id=root></div>")  # an SPA catch-all
    site.docs[PATHS["ucp_profile"]] = lambda: Response(b"\xef\xbb\xbf\n<!DOCTYPE html><p>Home</p>",  # IIS-style BOM
                                                       media_type="text/html")
    rep = run_preflight(site.base + "/")
    by = _protocol_findings(rep)
    assert list(by) == ["agent_protocols"]  # one quiet line, nothing per protocol
    line = by["agent_protocols"]
    assert line.status == "info" and line.title == "No agent protocol documents (Poppy, A2A, AI Catalog, UCP, Web Bot Auth)"
    assert "/.well-known/poppy.json not found" in line.detail
    assert "/.well-known/ucp not found" in line.detail

    # A document that couldn't be checked (blocked, a server error) is never reported as absent.
    site.docs[PATHS["a2a_agent_card"]] = lambda: PlainTextResponse("no", status_code=403)
    line = _protocol_findings(run_preflight(site.base + "/"))["agent_protocols"]
    assert line.title == "No agent protocol documents found; 1 couldn't be checked"
    assert "/.well-known/agent-card.json HTTP 403" in line.detail
    for path in PATHS.values():
        site.docs[path] = lambda: PlainTextResponse("no", status_code=403)
    line = _protocol_findings(run_preflight(site.base + "/"))["agent_protocols"]
    assert line.title == "Agent protocol documents couldn't be checked (Poppy, A2A, AI Catalog, UCP, Web Bot Auth)"


def test_preflight_never_follows_protocol_redirects_off_the_origin(axl_env, protocol_site, elsewhere):
    from starlette.responses import RedirectResponse

    from axlaunchpad.preflight import run_preflight

    other, other_hits = elsewhere
    site = protocol_site
    site.docs[PATHS["poppy"]] = lambda: RedirectResponse(other + "/.well-known/poppy.json")
    site.docs[PATHS["ucp_profile"]] = lambda: RedirectResponse("/ucp-profile.json")  # same origin, but UCP forbids it
    site.docs["/ucp-profile.json"] = _json(UCP_PROFILE)
    site.docs[PATHS["web_bot_auth"]] = _json(WBA_DIR, WBA_TYPE)
    rep = run_preflight(site.base + "/")
    by = _protocol_findings(rep)
    assert by["poppy"].status == "info" and "redirects to another host, not followed" in by["poppy"].title
    assert other in by["poppy"].detail
    assert other_hits == []
    assert "UCP profile endpoints must not redirect" in by["ucp_profile"].detail
    assert by["web_bot_auth"].title.startswith("Web Bot Auth key directory found")
    assert by["agent_protocols"].title == "No other agent protocol documents"


@pytest.mark.parametrize(("budget", "seconds"), [("TOTAL_BUDGET_S", 2.0), ("PROTOCOL_BUDGET_S", 1.0)])
def test_preflight_stays_in_budget_when_every_well_known_url_hangs(axl_env, protocol_site, monkeypatch,
                                                                   budget, seconds):
    import time

    from axlaunchpad import preflight

    monkeypatch.setattr(preflight, budget, seconds)
    site = protocol_site
    for path in PATHS.values():
        site.docs[path] = site.hang
    t = time.monotonic()
    rep = preflight.run_preflight(site.base + "/")
    elapsed = time.monotonic() - t
    assert elapsed < seconds + 1.5, elapsed
    by = {f.check: f for f in rep.findings}
    assert by["reachable"].status == "pass" and by["no_js_content"].status == "pass"  # other checks unharmed
    assert by["agent_protocols"].detail.count("timed out") == len(PATHS)


def test_poppy_document_reached_with_a_query_is_not_used(axl_env, protocol_site):
    from starlette.responses import RedirectResponse

    from axlaunchpad.preflight import run_preflight

    site = protocol_site
    served = []

    def poppy():  # first a same-origin redirect to the same path with a query, then the document
        served.append(1)
        return RedirectResponse(PATHS["poppy"] + "?v=2") if len(served) == 1 else _json(_poppy_doc(site.domain))()

    site.docs[PATHS["poppy"]] = poppy
    f = _protocol_findings(run_preflight(site.base + "/"))["poppy"]
    assert f.title.endswith("is malformed") and "with no query" in f.detail and "?v=2" in f.detail


# --- Text safety (lone surrogates, invisible and bidi characters) --------------------------------

def test_clean_text_removes_invisible_and_unencodable_characters():
    from axlaunchpad.preflight import _clip, clean_text

    s = "a\u061cb\u200bc\u200dd\u2060e\u180ef\ufeffg\U000e0041h\u202ei\u2028j\ud800k\x1blé"
    out = clean_text(s)
    out.encode("utf-8")  # no lone surrogate left
    assert out == "a b c d e f g h i j\ufffdk lé"
    assert _clip("Bank\u200b\u2066Org\ufeff\u061c " * 50, 20) == "Bank Org Bank Org Ba…"
    assert clean_text("plain ASCII stays") == "plain ASCII stays"


def _invoke(*args):
    from typer.testing import CliRunner

    from axlaunchpad import cli

    return CliRunner().invoke(cli.app, list(args))


def test_lone_surrogates_in_site_text_never_crash_the_report(axl_env, protocol_site, tmp_path, monkeypatch):
    from axlaunchpad import cli, verification
    from axlaunchpad.preflight import run_preflight

    monkeypatch.setattr(verification, "SERVER_MODE", False)
    site = protocol_site
    # JSON escapes for a lone surrogate, then ALM, word joiner, Mongolian vowel separator, a tag character.
    name = "Bank \\ud800 \\u061c\\u2060\\u180e\\udb40\\udc41 Inc"
    doc = json.dumps(_poppy_doc(site.domain)).replace("Demo [bold]Bank[/bold]\\nInc", name).encode()
    site.docs[PATHS["poppy"]] = _json(doc)
    card = json.dumps(_a2a_card("https://a.example")).replace('"Rates helper"', '"Rates \\udcff"').encode()
    site.docs[PATHS["a2a_agent_card"]] = _json(card)
    rep = run_preflight(site.base + "/")
    by = _protocol_findings(rep)
    assert by["poppy"].title == "Poppy discovery document found: Bank \ufffd Inc"
    assert by["a2a_agent_card"].title == "A2A agent card found: Rates \ufffd"
    for f in rep.findings:
        (f.title + f.detail + (f.fix or "")).encode("utf-8")

    out = tmp_path / "pre.json"
    r = _invoke("preflight", site.base + "/", "--json", str(out))
    assert r.exit_code == 0, r.output
    assert any(f["title"].endswith("Bank \ufffd Inc") for f in json.loads(out.read_text(encoding="utf-8"))["findings"])

    # --json is written even when printing fails.
    def terminal_that_cant_encode(*args, **kwargs):
        raise UnicodeEncodeError("utf-8", "", 0, 1, "surrogates not allowed")

    out.unlink()
    monkeypatch.setattr(cli.con, "rule", terminal_that_cant_encode)
    r = _invoke("preflight", site.base + "/", "--json", str(out))
    assert r.exit_code == 2 and out.exists()


# --- Time budget (F1): no wait outlasts it, however slowly a site answers --------------------------

@pytest.fixture()
def raw_site():
    """Start raw-socket HTTP servers: raw_site(respond) -> base URL, where respond(path, conn, stop) writes
    the whole response. Stopped (and slow responders released) at teardown."""
    import socket
    import threading

    stop = threading.Event()

    def start(respond):
        srv = socket.socket()
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(64)
        srv.settimeout(0.1)

        def one(conn):
            try:
                conn.settimeout(5)
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    data += chunk
                respond(data.split(b" ", 2)[1].decode("latin-1"), conn, stop)
            except OSError:
                pass
            finally:
                conn.close()

        def loop():
            while not stop.is_set():
                try:
                    conn, _ = srv.accept()
                except OSError:
                    continue
                threading.Thread(target=one, args=(conn,), daemon=True).start()
            srv.close()

        threading.Thread(target=loop, daemon=True).start()
        return f"http://127.0.0.1:{srv.getsockname()[1]}"

    yield start
    stop.set()


WORDS_PAGE = b"<html><body><p>" + b" ".join([b"rate"] * 80) + b"</p></body></html>"


def _ok(conn, body=WORDS_PAGE, ctype=b"text/html"):
    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: " + ctype + b"\r\nContent-Length: " + str(len(body)).encode()
                 + b"\r\nConnection: close\r\n\r\n" + body)


def _drip(conn, stop, mode):
    """One byte every 0.2 s for up to 15 s: of a header line, or of a chunked body."""
    import time

    if mode == "headers":
        conn.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
    else:
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nTransfer-Encoding: chunked\r\n\r\n")
    end = time.monotonic() + 15
    while time.monotonic() < end and not stop.is_set():
        conn.sendall(b"a" if mode == "headers" else b"1\r\na\r\n")
        time.sleep(0.2)


@pytest.mark.parametrize(("slow", "mode"), [("/", "headers"), ("/", "body"), ("/.well-known/", "headers")])
def test_preflight_ends_on_time_however_slowly_a_site_answers(axl_env, raw_site, monkeypatch, slow, mode):
    import threading
    import time

    from axlaunchpad import preflight

    monkeypatch.setattr(preflight, "TOTAL_BUDGET_S", 2.0)
    monkeypatch.setattr(preflight, "PROTOCOL_BUDGET_S", 1.0)
    monkeypatch.setattr(preflight, "REQUEST_BUDGET_S", 1.5)

    def respond(path, conn, stop):
        if path == slow or (slow.endswith("/") and slow != "/" and path.startswith(slow)):
            _drip(conn, stop, mode)
        elif path == "/":
            _ok(conn)
        else:
            conn.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")

    base = raw_site(respond)
    t = time.monotonic()
    rep = preflight.run_preflight(base + "/")
    assert time.monotonic() - t < 3.0
    assert not [th.name for th in threading.enumerate() if th.name.startswith("axl-preflight-")]
    by = {f.check: f for f in rep.findings}
    if slow == "/":  # cut off by the time limit: a failure to fetch, never "almost no text"
        assert by["reachable"].status == "fail" and "time limit" in by["reachable"].detail
        assert "no_js_content" not in by
    else:
        assert by["reachable"].status == "pass" and by["no_js_content"].status == "pass"
        assert by["agent_protocols"].detail.count("timed out") == len(PATHS)


def test_robots_for_unverified_sites_is_read_within_the_request_budget(axl_env, raw_site, monkeypatch):
    import time

    from axlaunchpad import preflight

    monkeypatch.setattr(preflight, "REQUEST_BUDGET_S", 1.0)
    base = raw_site(lambda path, conn, stop: _drip(conn, stop, "headers"))
    t = time.monotonic()
    rules, note = preflight.read_robots(base, allow_internal=True)
    assert time.monotonic() - t < 2.0
    assert rules is None and "timed out" in note and "every page counts as disallowed" in note


# --- Results that couldn't be checked are never reported as absence (F4) ---------------------------

def test_unreadable_files_are_not_reported_as_missing_or_allowed(axl_env, protocol_site, monkeypatch):
    from starlette.responses import PlainTextResponse

    from axlaunchpad import preflight
    from axlaunchpad.preflight import AI_AGENTS, run_preflight

    site = protocol_site
    site.docs["/robots.txt"] = lambda: PlainTextResponse("busy", status_code=503)
    site.docs["/sitemap.xml"] = lambda: PlainTextResponse("no", status_code=403)
    site.docs["/llms.txt"] = lambda: PlainTextResponse("oops", status_code=500)
    rep = run_preflight(site.base + "/")
    by = {f.check: f for f in rep.findings}
    assert by["robots_txt"].status == "warn" and by["robots_txt"].title == "robots.txt couldn't be read (HTTP 503)"
    assert "RFC 9309" in by["robots_txt"].detail
    assert rep.robots == []  # no agent is marked allowed (or disallowed) on a guess
    assert "robots_agents" not in by
    assert by["sitemap"].title == "Sitemap couldn't be checked (HTTP 403)"
    assert by["llms_txt"].title == "llms.txt couldn't be checked (HTTP 500)"

    site.docs["/robots.txt"] = lambda: PlainTextResponse("gone", status_code=404)  # 4xx: no rules (RFC 9309)
    rep = run_preflight(site.base + "/")
    assert {f.check: f for f in rep.findings}["robots_txt"].title == "No robots.txt"
    assert len(rep.robots) == len(AI_AGENTS) and all(r["allowed"] for r in rep.robots)

    site.docs["/robots.txt"] = site.hang  # timed out: couldn't be checked
    monkeypatch.setattr(preflight, "REQUEST_BUDGET_S", 1.0)
    rep = run_preflight(site.base + "/")
    by = {f.check: f for f in rep.findings}
    assert by["robots_txt"].title == "robots.txt couldn't be checked (timed out)" and rep.robots == []


def test_robots_txt_with_a_bom_is_read(axl_env, protocol_site):
    from starlette.responses import Response

    from axlaunchpad.preflight import read_robots, run_preflight

    site = protocol_site
    site.docs["/robots.txt"] = lambda: Response(b"\xef\xbb\xbfUser-agent: *\nDisallow: /\n", media_type="text/plain")
    rules, _ = read_robots(site.base, allow_internal=True)
    assert rules == [(False, "/")]
    rep = run_preflight(site.base + "/")
    assert not any(r["allowed"] for r in rep.robots)


# --- What preflight may fetch: robots.txt on unverified sites, authorised paths (F3, F10) ----------

ROBOTS = ("User-agent: *\nAllow: /$\nDisallow: /private\nDisallow: /.well-known/\nDisallow: /llms.txt\n"
          "Disallow: /sitemap.xml\n")


@pytest.fixture()
def robots_site(protocol_site):
    """A site whose robots.txt disallows everything but the home page and /savings, which redirects into
    /private. It publishes every discovery document, a sitemap and llms.txt, so a fetch would show."""
    from starlette.responses import PlainTextResponse, RedirectResponse, Response

    site = protocol_site
    site.docs.update({"/robots.txt": lambda: PlainTextResponse(ROBOTS),
                      "/savings": lambda: RedirectResponse("/private/rates"),
                      "/sitemap.xml": lambda: Response("<urlset/>", media_type="application/xml"),
                      "/llms.txt": lambda: PlainTextResponse("# Bank\n"),
                      PATHS["poppy"]: _json(_poppy_doc(site.domain)),
                      PATHS["ucp_profile"]: _json(UCP_PROFILE)})
    return site


def _disallowed_hits(site):
    return [h[0] for h in site.hits if h[0].startswith(("/private", "/.well-known/poppy", "/.well-known/agent-card",
                                                        "/.well-known/ai-catalog", "/.well-known/ucp",
                                                        "/.well-known/http-message"))
            or h[0] in ("/llms.txt", "/sitemap.xml")]


def test_preflight_checks_every_url_and_redirect_hop_against_the_scope(axl_env, robots_site):
    from axlaunchpad.preflight import run_preflight
    from axlaunchpad.verification import Scope, parse_robots

    site = robots_site
    scope = Scope(origin=site.base, read_only=True, robots_rules=parse_robots(ROBOTS))
    rep = run_preflight(site.base + "/", scope=scope)
    by = {f.check: f for f in rep.findings}
    assert by["reachable"].status == "pass" and by["robots_agents"].status == "pass"
    assert by["sitemap"].title == "Sitemap couldn't be checked (not fetched: robots.txt disallows it)"
    assert by["llms_txt"].title == "llms.txt couldn't be checked (not fetched: robots.txt disallows it)"
    assert by["agent_protocols"].detail.count("not fetched: robots.txt disallows it") == len(PATHS)
    assert "poppy" not in by and _disallowed_hits(site) == []

    rep = run_preflight(site.base + "/savings", scope=scope)  # the redirect hop is checked too
    assert rep.findings[0].check == "reachable" and rep.findings[0].status == "fail"
    assert "It redirects to /private/rates; robots.txt disallows it" in rep.findings[0].detail
    assert _disallowed_hits(site) == []

    paths = Scope(origin=site.base, allowed_paths=["/login", "/savings"])  # an attestation's --path
    rep = run_preflight(site.base + "/savings", scope=paths)
    assert "outside the paths this site is authorised for" in rep.findings[0].detail
    assert {h[0] for h in site.hits} <= {"/robots.txt", "/savings"}


def test_unverified_preflight_respects_robots_and_labels_everything(axl_env, robots_site, monkeypatch):
    from axlaunchpad import verification
    from axlaunchpad.db import set_setting

    site = robots_site
    monkeypatch.setattr(verification, "SERVER_MODE", False)
    monkeypatch.setattr(verification, "is_target_usable",  # as for a public site nobody verified
                        lambda t, allowlist=None, read_only=False: (True, "read-only: not verified"))
    set_setting("identify_traffic", False)  # never off for a site nobody authorised
    r = _invoke("preflight", site.base + "/private/statements")
    assert r.exit_code == 2 and "robots.txt disallows /private/statements" in r.output
    r = _invoke("preflight", site.base + "/")
    assert r.exit_code == 0, r.output
    assert "robots.txt respected for every URL fetched" in r.output
    assert "not fetched: robots.txt disallows it" in r.output
    assert _disallowed_hits(site) == []
    ours = [h for h in site.hits if h[0] != verification.WELL_KNOWN_PATH]  # verification's probe is its own
    assert ours and all(h[1] == "preflight" and "AXLaunchpad/" in h[2] for h in ours)


def test_preflight_keeps_to_the_authorised_paths_and_test_windows(axl_env, robots_site, monkeypatch):
    from starlette.responses import HTMLResponse

    from axlaunchpad import verification
    from axlaunchpad.db import Target, session, utcnow

    site = robots_site
    monkeypatch.setattr(verification, "SERVER_MODE", False)
    site.docs["/login"] = lambda: HTMLResponse("<p>" + " ".join(["sign in"] * 40) + "</p>")
    with session() as s:
        s.add(Target(name="site", base_url=site.base, origin=site.base, token="t", verification_status="exempt",
                     scope={"allowed_paths": ["/login"]}))
    r = _invoke("preflight", site.base + "/accounts/statements")
    assert r.exit_code == 2 and "/accounts/statements is outside the paths" in r.output, r.output
    assert "Verify ownership" not in r.output and site.hits == []
    r = _invoke("preflight", site.base + "/login")
    assert r.exit_code == 0, r.output
    assert "not fetched: outside the authorised paths" in r.output
    assert {h[0] for h in site.hits} <= {"/login", "/robots.txt"}

    day = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"][(utcnow().weekday() + 3) % 7]
    with session() as s:
        s.query(Target).filter(Target.origin == site.base).one().scope = {"test_windows": [f"{day} 00:00-23:59"]}
    r = _invoke("preflight", site.base + "/login")
    assert r.exit_code == 2 and "outside the test windows" in r.output


# --- Connections go only to the addresses checked (F5) ------------------------------------------

def test_preflight_connects_only_to_the_addresses_it_checked(axl_env, protocol_site, monkeypatch):
    import socket

    from axlaunchpad.preflight import run_preflight

    site = protocol_site
    port = int(site.base.rsplit(":", 1)[1])
    real = socket.getaddrinfo
    lookups: list[str] = []

    def rebinding(host, *a, **k):  # a TTL-0 name: 127.0.0.1 first, then an address nobody answers on
        if host == "rebind.test":
            lookups.append(host)
            return real("127.0.0.1" if len(lookups) == 1 else "192.0.2.1", *a, **k)
        return real(host, *a, **k)

    monkeypatch.setattr(socket, "getaddrinfo", rebinding)
    rep = run_preflight(f"http://rebind.test:{port}/")  # a public name: internal addresses are refused
    assert rep.findings[0].status == "fail" and "private address (127.0.0.1)" in rep.findings[0].detail
    assert site.hits == []

    lookups.clear()  # an allowlisted internal host: resolved once, and every connection goes there
    rep = run_preflight(f"http://rebind.test:{port}/", allow_internal=True)
    assert len(lookups) == 1
    assert {f.check: f for f in rep.findings}["reachable"].status == "pass"
    assert {h[0] for h in site.hits} >= {"/robots.txt", "/sitemap.xml", *PATHS.values()}
