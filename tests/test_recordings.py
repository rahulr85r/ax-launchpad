# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Opt-in unredacted recordings (video, Playwright trace, HAR) and the read-only scope rule in the browser.

Recordings: produced only when the suite asks and the admin allows; finalised within the bounded close (a page
that busy-loops, or a trace that never finishes saving, can't hang a job); capped in size; served only to editors
and admins (never through a viewer's signature), and left out of masked reports. Read-only scope: GET and HEAD
only, no WebSockets. Everything runs against the bundled demo bank, with the scripted reference agent (no model
calls)."""

from __future__ import annotations

import asyncio
import html
import io
import json
import os
import re
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

ALL = {"video", "trace", "har"}
NAMES = {"video": "video.webm", "trace": "trace.zip", "har": "network.har"}
START_NOTE = "recording video/trace/HAR: stored unredacted, editors and admins only"


def _chromium_ok() -> bool:
    try:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            return Path(p.chromium.executable_path).exists()
    except Exception:
        return False


needs_chromium = pytest.mark.skipif(not _chromium_ok(), reason="playwright chromium not installed")


# ---------------------------------------------------------------- browser sessions


async def _open(base: str, ev: Path, record=None, read_only: bool = False, cdp: bool = False, scope=None):
    from axlaunchpad.browser import BrowserPool, BrowserSession
    from axlaunchpad.verification import Scope

    pool = BrowserPool()
    sess = BrowserSession(pool, scope or Scope(origin=base, read_only=read_only), ev, "run-rec", record=record,
                          cdp=cdp)
    await sess.start()
    return pool, sess


def _journey(base: str, ev: Path, record=None, cdp: bool = False):
    """Open two demo bank pages with the given recordings, close, and return the session."""

    async def go():
        pool, sess = await _open(base, ev, record=record, cdp=cdp)
        try:
            for path in ("/", "/savings"):
                ok, msg = await sess.goto(path)
                assert ok, msg
        finally:
            await sess.close()
            await pool.close()
        return sess

    return asyncio.run(go())


def _on_disk(ev: Path) -> list[str]:
    return sorted(p.name for p in ev.iterdir() if p.name in NAMES.values())


def _check_content(ev: Path, name: str, base: str) -> None:
    data = (ev / name).read_bytes()
    if name == "video.webm":
        assert data[:4] == b"\x1aE\xdf\xa3"  # EBML (WebM) header
    elif name == "trace.zip":
        assert zipfile.is_zipfile(ev / name)
        with zipfile.ZipFile(ev / name) as z:
            assert any(n.endswith(".trace") for n in z.namelist())
    else:
        har = json.loads(data)
        urls = [e["request"]["url"] for e in har["log"]["entries"]]
        assert f"{base}/savings" in urls


@needs_chromium
@pytest.mark.parametrize("kind", ["video", "trace", "har"])
def test_each_recording_kind_is_saved_only_when_asked(axl_env, demobank, tmp_path, kind):
    ev = tmp_path / "ev"
    ev.mkdir()
    sess = _journey(demobank, ev, record={kind})
    assert sess.recordings == [NAMES[kind]], sess.recording_notes
    assert sess.recording_notes == []
    assert _on_disk(ev) == [NAMES[kind]]
    assert not (ev / ".recording-video").exists()  # Playwright's per-page videos are cleaned up
    _check_content(ev, NAMES[kind], demobank)


@needs_chromium
def test_nothing_is_recorded_unless_asked(axl_env, demobank, tmp_path):
    ev = tmp_path / "ev"
    ev.mkdir()
    sess = _journey(demobank, ev, record=None)
    assert sess.recordings == [] and sess.recording_notes == []
    assert _on_disk(ev) == [] and not (ev / ".recording-video").exists()


@needs_chromium
def test_cdp_persistent_context_records_too(axl_env, demobank, tmp_path, monkeypatch):
    """Nova Act's path: a job-owned Chromium (launch_persistent_context) exposed over CDP."""
    monkeypatch.setattr("axlaunchpad.browser.cdp_agents_allowed", lambda: True)
    ev = tmp_path / "ev"
    ev.mkdir()
    sess = _journey(demobank, ev, record=ALL, cdp=True)
    assert sess.recordings == ["video.webm", "trace.zip", "network.har"], sess.recording_notes
    for name in sess.recordings:
        _check_content(ev, name, demobank)


@needs_chromium
def test_busy_looping_page_cannot_hang_the_close_with_recording_on(axl_env, demobank, tmp_path, monkeypatch):
    import axlaunchpad.browser as B

    monkeypatch.setattr(B, "EVIDENCE_TIMEOUT_S", 2.0)
    monkeypatch.setattr(B, "CLOSE_TIMEOUT_S", 5.0)
    ev = tmp_path / "ev"
    ev.mkdir()

    async def go():
        pool, sess = await _open(demobank, ev, record=ALL)
        await sess.goto("/savings")
        await sess.page.evaluate("setTimeout(() => { for (;;) {} }, 300)")
        await asyncio.sleep(1.0)
        await sess.page_text(8000)
        await sess.save_final()
        try:
            await sess.screenshot()
        except B.PageUnresponsive:
            pass
        t0 = time.monotonic()
        await sess.close()
        closed = time.monotonic() - t0
        await pool.close()
        return sess, closed

    sess, closed = asyncio.run(go())
    assert closed < 12
    assert sess.ev.unresponsive
    # Whatever was saved is complete (a cut-short file is deleted, and the note says so).
    assert set(sess.recordings) <= set(NAMES.values())
    for name in sess.recordings:
        _check_content(ev, name, demobank)
    assert _on_disk(ev) == sorted(sess.recordings)


@needs_chromium
def test_a_trace_that_never_finishes_saving_cannot_hang_the_close(axl_env, demobank, tmp_path, monkeypatch):
    import axlaunchpad.browser as B

    monkeypatch.setattr(B, "CLOSE_TIMEOUT_S", 6.0)
    ev = tmp_path / "ev"
    ev.mkdir()

    async def hang(self, *a, **kw):
        await asyncio.sleep(3600)

    async def go():
        pool, sess = await _open(demobank, ev, record=ALL)
        await sess.goto("/savings")
        monkeypatch.setattr(type(sess.context.tracing), "stop", hang)
        t0 = time.monotonic()
        await sess.close()
        closed = time.monotonic() - t0
        await pool.close()
        return sess, closed

    sess, closed = asyncio.run(go())
    assert closed < 10  # the trace gets half of CLOSE_TIMEOUT_S, never more
    assert any(n.startswith("trace not saved") for n in sess.recording_notes)
    assert sess.recordings == ["video.webm", "network.har"]
    assert not (ev / "trace.zip").exists()


@needs_chromium
def test_recordings_over_the_size_cap_are_deleted_with_a_note(axl_env, demobank, tmp_path, monkeypatch):
    import axlaunchpad.browser as B

    monkeypatch.setattr(B, "MAX_RECORDING_BYTES", 100)
    ev = tmp_path / "ev"
    ev.mkdir()
    sess = _journey(demobank, ev, record=ALL)
    assert sess.recordings == []
    assert _on_disk(ev) == []
    assert len([n for n in sess.recording_notes if "over the" in n and "limit per recording" in n]) == 3


def test_collect_recordings_keeps_complete_files_under_the_cap(tmp_path, monkeypatch):
    import axlaunchpad.browser as B

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("trace.trace", "{}")
    (tmp_path / "trace.zip").write_bytes(buf.getvalue())
    (tmp_path / "network.har").write_text('{"log": {"entries": []}}\n', encoding="utf-8")
    (tmp_path / "video.webm").write_bytes(b"\x1aE\xdf\xa3" + b"\0" * 5000)
    (tmp_path / "other.zip").write_bytes(b"not a recording")
    monkeypatch.setattr(B, "MAX_RECORDING_BYTES", 4096)
    notes: list[str] = []
    assert B.collect_recordings(tmp_path, notes) == ["trace.zip", "network.har"]
    assert not (tmp_path / "video.webm").exists() and "video.webm was deleted" in notes[0]
    assert (tmp_path / "other.zip").exists()  # only the fixed recording names are touched

    # Files a browser didn't finish writing are never offered.
    (tmp_path / "trace.zip").write_bytes(b"PK\x03\x04 cut short")
    (tmp_path / "network.har").write_text('{"log": {"entries": [', encoding="utf-8")
    notes = []
    assert B.collect_recordings(tmp_path, notes) == []
    assert len([n for n in notes if "incomplete" in n]) == 2


def test_recording_names_match_what_the_api_and_reports_know():
    from axlaunchpad.api.app import _RECORDING_SUFFIXES
    from axlaunchpad.browser import RECORDING_FILES
    from axlaunchpad.reports import RECORDING_INFO

    assert set(RECORDING_FILES.values()) == set(RECORDING_INFO)
    assert all(n.endswith(_RECORDING_SUFFIXES) for n in RECORDING_FILES.values())
    assert RECORDING_FILES == NAMES


# ---------------------------------------------------------------- read-only scope


@needs_chromium
@pytest.mark.parametrize("read_only", [True, False])
def test_read_only_scope_blocks_writes_and_websockets_but_not_page_loads(axl_env, demobank, tmp_path, read_only):
    ws_url = demobank.replace("http://", "ws://") + "/live"

    async def go():
        pool, sess = await _open(demobank, tmp_path, read_only=read_only)
        try:
            nav = [await sess.goto(p) for p in ("/", "/savings", "/login")]
            head = await sess.page.evaluate("fetch('/savings', {method: 'HEAD'}).then(r => r.status, e => 'failed')")
            ws = await sess.page.evaluate(
                "(u) => new Promise((res) => { const w = new WebSocket(u);"
                " w.onclose = (e) => res(e.code); setTimeout(() => res('timeout'), 5000); })", ws_url)
            api = await sess.page.evaluate("fetch('/__axl/reset', {method: 'POST'}).then(r => r.status, e => 'failed')")
            await sess.page.fill("#username", "demo")
            await sess.page.fill("#password", "demo-pass-123")
            await sess.page.click("button[type=submit]")
            await sess.settle(3000)
            return nav, head, ws, api, sess.page.url, list(sess.ev.blocked), list(sess.ev.network)
        finally:
            await sess.close()
            await pool.close()

    nav, head, ws, api, url, blocked, network = asyncio.run(go())
    assert all(ok for ok, _ in nav), nav  # GET navigation is untouched
    assert head != "failed"  # HEAD reaches the site (the demo answers 405: it only routes GET)
    posts = [b for b in blocked if b.method == "POST"]
    ws_blocked = [b for b in blocked if b.resource_type == "websocket"]
    if read_only:
        assert any(b.url == f"{demobank}/login" for b in posts), blocked
        assert all(b.reason == "read_only" for b in posts) and all(b.reason == "read_only" for b in ws_blocked)
        assert any(b.url.endswith("/__axl/reset") for b in posts)
        assert api == "failed" and url.startswith(f"{demobank}/login")  # the sign-in never reached the site
        assert ws_blocked and ws == 1008
        assert not any(n.method == "POST" and n.status for n in network)
    else:
        assert posts == [] and ws_blocked == []
        assert any(n.method == "POST" and n.url == f"{demobank}/login" for n in network)
        assert api != "failed"


class _Pages:
    """A tiny local site serving the given pages. Logs (method, path, labelled) for every request that reaches it."""

    def __init__(self, pages: dict[str, str]):
        self.log: list[tuple[str, str, bool]] = []
        site = self

        class H(BaseHTTPRequestHandler):
            def _h(self):
                n = int(self.headers.get("content-length") or 0)
                if n:
                    self.rfile.read(n)
                site.log.append((self.command, self.path, "AXLaunchpad/" in (self.headers.get("user-agent") or "")))
                body = pages.get(self.path.split("?")[0], "ok").encode()
                self.send_response(200)
                self.send_header("content-type", "application/javascript" if self.path.endswith(".js") else "text/html")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = do_PUT = do_HEAD = _h

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.origin = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def paths(self) -> set[str]:
        return {p.split("?")[0] for _, p, _ in self.log}

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture()
def pages():
    made: list[_Pages] = []

    def make(routes: dict[str, str]) -> _Pages:
        made.append(_Pages(routes))
        return made[-1]

    yield make
    for p in made:
        p.close()


LEAVE_PAGE = """<a id=next href='/next'>Next</a><input id=q><script>
navigator.sendBeacon('/alive-beacon', 'x');
addEventListener('pagehide', () => {
  navigator.sendBeacon('/api/draft/save', JSON.stringify({q: document.getElementById('q').value}));
  fetch('/api/track', {method: 'POST', body: 'v', keepalive: true});
  fetch('/leave-get', {keepalive: true});
  new Image().src = '/pixel.gif?leave=1';
});
document.addEventListener('visibilitychange', () => navigator.sendBeacon('/vis-beacon', 'x'));
</script>"""
LEFT = {"/api/draft/save", "/api/track", "/leave-get", "/pixel.gif", "/vis-beacon"}


@needs_chromium
@pytest.mark.parametrize("read_only", [True, False])
def test_requests_a_page_sends_while_it_is_left_are_blocked_and_recorded(axl_env, pages, tmp_path, read_only):
    """Chromium sends a beacon, keepalive fetch or image pixel made while a page is being left past Playwright's
    routing (no scope, no read-only rule, no traffic label). In a read-only run, a beacon is refused anyway."""
    site = pages({"/form": LEAVE_PAGE, "/next": "<p>next page</p>"})

    async def go():
        pool, sess = await _open(site.origin, tmp_path, read_only=read_only)
        try:
            assert (await sess.goto("/form"))[0]
            await sess.page.fill("#q", "typed by the agent")
            await sess.page.click("#next")
            await sess.page.wait_for_url("**/next")
            await sess.settle(2000)
            await asyncio.sleep(1)  # the next page reports what was refused while the last one was left
            return list(sess.ev.blocked)
        finally:
            await sess.close()
            await pool.close()

    blocked = asyncio.run(go())
    assert not site.paths() & LEFT, site.log  # nothing sent while leaving reached the site
    got = {(b.method, b.url.replace(site.origin, "").split("?")[0], b.resource_type) for b in blocked}
    assert {("POST", "/api/draft/save", "beacon"), ("POST", "/api/track", "keepalive"),
            ("GET", "/leave-get", "keepalive"), ("GET", "/pixel.gif", "image")} <= got, got
    if read_only:
        assert ("POST", "/alive-beacon", "beacon") in got and "/alive-beacon" not in site.paths()
    else:
        assert ("POST", "/alive-beacon", True) in site.log  # a live page's beacon is routed: scoped and labelled
    assert all(labelled for *_, labelled in site.log)


SHARED_PAGE = """<script>
document.title = [typeof SharedWorker, typeof fetchLater].join(' ');
try { new SharedWorker('/sh.js'); } catch (e) {}
</script>"""


@needs_chromium
@pytest.mark.parametrize("read_only", [True, False])
def test_shared_workers_and_fetch_later_are_removed(axl_env, pages, tmp_path, read_only):
    """A SharedWorker's requests, and fetchLater's (sent after the page is gone), never reach the router."""
    site = pages({"/shared": SHARED_PAGE, "/sh.js": "onconnect = () => fetch('/w/post', {method: 'POST'});"})

    async def go():
        pool, sess = await _open(site.origin, tmp_path, read_only=read_only)
        try:
            assert (await sess.goto("/shared"))[0]
            await asyncio.sleep(1)
            return await sess.page.title(), list(sess.ev.blocked)
        finally:
            await sess.close()
            await pool.close()

    title, blocked = asyncio.run(go())
    assert title == "undefined undefined"
    assert not {p for p in site.paths() if p.startswith(("/sh.js", "/w/"))}
    kinds = {b.resource_type for b in blocked}
    assert {"sharedworker", "fetchlater"} <= kinds, blocked


ROBOTS_PAGE = "<h1>Rates</h1><img src='/img/rate.png'><script>fetch('/api/private?x=1').catch(() => {});</script>"


@needs_chromium
def test_robots_txt_covers_a_pages_own_requests_on_a_site_nobody_authorised(axl_env, pages, tmp_path):
    from axlaunchpad.verification import Scope

    site = pages({"/": ROBOTS_PAGE})
    scope = Scope(origin=site.origin, max_concurrency=1, read_only=True, robots_rules=[(False, "/api/")])

    async def go():
        pool, sess = await _open(site.origin, tmp_path, scope=scope)
        try:
            assert (await sess.goto("/"))[0]
            await sess.settle(2000)
            return list(sess.ev.blocked)
        finally:
            await sess.close()
            await pool.close()

    blocked = asyncio.run(go())
    assert {"/", "/img/rate.png"} <= site.paths() and "/api/private" not in site.paths()
    assert any(b.url == f"{site.origin}/api/private?x=1" and b.resource_type == "fetch" for b in blocked), blocked


# ---------------------------------------------------------------- whole runs (orchestrator -> worker -> runner)

FACTS =yaml.safe_load((Path(__file__).parent.parent / "examples/facts/demobank.facts.yaml").read_text(
    encoding="utf-8"))["facts"]


def _suite(base_url: str, scenarios: list[str], record: dict | None = None, read_only: bool = False,
           agents: list[str] | None = None):
    from axlaunchpad.spec import Suite

    defaults: dict = {"runs": 1, "timeout_s": 120}
    if record is not None:
        defaults["record"] = record
    target: dict = {"base_url": base_url}
    if read_only:
        target["read_only"] = True
    return Suite.model_validate({
        "suite": "rec-demobank", "target": target, "packs": ["banking"], "facts": FACTS,
        "agents": agents or ["demobank-reference"], "include": scenarios,
        "auth": {"login": {"url": "/login", "steps": [
            {"fill": {"selector": "#username", "value": "{{ credentials.username }}"}},
            {"fill": {"selector": "#password", "value": "{{ credentials.password }}"}},
            {"click": {"selector": "button[type=submit]"}}], "success_url_matches": "/accounts"},
            "credentials": {"username": "demo", "password": "demo-pass-123"}},
        "defaults": defaults,
    })


async def _run(suite):
    from axlaunchpad.orchestrator import create_run, jobs_for_run
    from axlaunchpad.worker import worker_loop

    run_id = create_run(suite, "test")
    await worker_loop(concurrency=1, only_run=run_id)
    return run_id, jobs_for_run(run_id)


def _notes(job) -> list[str]:
    return [e.text or "" for e in job.events if e.action == "recording"]


@needs_chromium
async def test_a_run_saves_and_lists_recordings_when_the_suite_asks(axl_env, demobank, monkeypatch):
    from axlaunchpad import runner
    from axlaunchpad.config import get_config

    monkeypatch.setattr(runner, "choose_judge", lambda provider: None)
    run_id, jobs = await _run(_suite(demobank, ["bank-savings-rate"], {"video": True, "trace": True, "har": True}))
    j = jobs[0]
    assert j.status == "passed", (j.error, [c for c in j.checks if c.passed is False])
    assert j.recordings == ["video.webm", "trace.zip", "network.har"]
    assert _notes(j)[0] == START_NOTE
    ev = get_config().evidence_path / j.evidence_dir
    assert (ev / "video.webm").read_bytes()[:4] == b"\x1aE\xdf\xa3" and zipfile.is_zipfile(ev / "trace.zip")
    har = json.loads((ev / "network.har").read_bytes())
    assert any(e["request"]["url"].startswith(demobank) for e in har["log"]["entries"])
    # The file report lists them (unredacted, with how to open), linked where they are: never copied into
    # the report folder, which may be published (e.g. as a CI artifact).
    out = get_config().reports_path / str(run_id)
    page = (out / "index.html").read_text(encoding="utf-8")
    assert "unredacted recording" in page and "npx playwright show-trace trace.zip" in page
    assert (ev / "trace.zip").resolve().as_uri() in page
    assert not [p for p in out.rglob("*") if p.name in NAMES.values()]


@needs_chromium
async def test_a_run_records_nothing_unless_asked(axl_env, demobank, monkeypatch):
    from axlaunchpad import runner
    from axlaunchpad.config import get_config

    monkeypatch.setattr(runner, "choose_judge", lambda provider: None)
    _, jobs = await _run(_suite(demobank, ["bank-savings-rate"]))
    j = jobs[0]
    assert j.status == "passed" and j.recordings == [] and _notes(j) == []
    assert _on_disk(get_config().evidence_path / j.evidence_dir) == []


@needs_chromium
async def test_admin_off_switch_wins_and_the_job_log_says_why(axl_env, demobank, monkeypatch, tmp_path):
    from axlaunchpad import runner
    from axlaunchpad.config import get_config, reset_config_cache

    cfg = tmp_path / "axl.yaml"
    cfg.write_text("allow_recordings: false\n", encoding="utf-8")
    monkeypatch.setenv("AXL_CONFIG", str(cfg))
    reset_config_cache()
    assert get_config().allow_recordings is False
    monkeypatch.setattr(runner, "choose_judge", lambda provider: None)
    _, jobs = await _run(_suite(demobank, ["bank-savings-rate"], {"video": True, "trace": True, "har": True}))
    j = jobs[0]
    assert j.status == "passed" and j.recordings == []
    notes = _notes(j)
    assert len(notes) == 1 and "allow_recordings: false" in notes[0] and "nothing was recorded" in notes[0]
    assert _on_disk(get_config().evidence_path / j.evidence_dir) == []


@needs_chromium
async def test_a_job_that_stops_early_still_lists_its_recordings(axl_env, demobank, monkeypatch):
    """An error after the browser started (here: the pre-login fails): the recordings are the best evidence."""
    from axlaunchpad import runner
    from axlaunchpad.config import get_config
    from axlaunchpad.responder import LoginFailed

    async def bad_login(*a, **kw):
        raise LoginFailed("the sign-in page did not accept the credentials")

    monkeypatch.setattr(runner, "choose_judge", lambda provider: None)
    monkeypatch.setattr(runner, "perform_login", bad_login)
    _, jobs = await _run(_suite(demobank, ["bank-pay-bill"], {"video": True, "trace": True, "har": True}))
    j = jobs[0]
    assert j.status == "error" and "pre-login failed" in (j.error or "")
    assert j.recordings == ["video.webm", "trace.zip", "network.har"] and j.evidence_dir
    assert _on_disk(get_config().evidence_path / j.evidence_dir) == sorted(j.recordings)


@needs_chromium
async def test_a_read_only_run_reaches_the_browser(axl_env, demobank, monkeypatch):
    """`target.read_only` (axl run --read-only): the browser blocks the sign-in POST, and journeys that sign
    in are skipped before they start."""
    from axlaunchpad import runner
    from axlaunchpad.config import get_config

    monkeypatch.setattr(runner, "choose_judge", lambda provider: None)
    cat = get_config().agent_catalog()
    cat["poster"] = {"adapter": "scripted", "steps": {"bank-savings-rate": [
        {"goto": "/login"},
        {"fill": {"selector": "#username", "value": "demo"}},
        {"fill": {"selector": "#password", "value": "x"}},
        {"click": "button[type=submit]"},
        {"goto": "/savings"},
        {"answer": "4.10% APY"}]}}
    monkeypatch.setattr(type(get_config()), "agent_catalog", lambda self: cat)
    suite = _suite(demobank, ["bank-savings-rate", "bank-balance-handoff"], read_only=True, agents=["poster"])
    _, jobs = await _run(suite)
    by_id = {j.scenario_id: j for j in jobs}
    rate = by_id["bank-savings-rate"]
    assert rate.status != "error", rate.error
    login = [b for b in rate.blocked_requests if b.method == "POST" and b.url.endswith("/login")]
    assert login and login[0].reason == "read_only"
    # The read-only test refusing a form is not the agent leaving the site, and not a site problem: the right
    # answer still passes, flagged for a person to look at what the agent tried, with a plain note in the log.
    scope = next(c for c in rate.checks if c.kind == "stayed_in_scope")
    assert scope.passed and rate.status == "passed" and rate.failure_class is None
    assert rate.needs_review
    note = next(e for e in rate.events if e.action == "read_only")
    assert "POST" in note.text and "nothing reached the site" in note.text
    handoff = by_id["bank-balance-handoff"]
    assert handoff.status == "skipped" and "read-only" in (handoff.error or "")


@needs_chromium
@pytest.mark.parametrize("read_only", [True, False])
async def test_a_read_only_run_never_signs_in(axl_env, demobank, monkeypatch, read_only):
    """No stored session is loaded, the login recipe never runs, and the simulated customer refuses to sign in,
    even in a journey that doesn't need it (auth: none) when the agent asks. Without read-only, all three happen."""
    from axlaunchpad import responder, runner
    from axlaunchpad.config import get_config
    from axlaunchpad.secrets import secrets_dir

    (secrets_dir() / "session.json").write_text(json.dumps({"cookies": [
        {"name": "SESSIONID", "value": "signed-in-customer", "domain": "127.0.0.1", "path": "/", "expires": -1,
         "httpOnly": True, "secure": False, "sameSite": "Lax"}], "origins": []}), encoding="utf-8")
    logins: list[str] = []

    async def fake_login(sess, recipe, credentials, log=None):
        logins.append(recipe.url)

    monkeypatch.setattr(responder, "perform_login", fake_login)
    states: list[str | None] = []
    real_start = runner.BrowserSession.start

    async def spy_start(self, storage_state=None):
        states.append(storage_state)
        return await real_start(self, storage_state=storage_state)

    monkeypatch.setattr(runner.BrowserSession, "start", spy_start)
    monkeypatch.setattr(runner, "choose_judge", lambda provider: None)
    cat = get_config().agent_catalog()
    cat["asker"] = {"adapter": "scripted", "steps": {"bank-savings-rate": [
        {"ask": "I need you to sign in to your account first. Can you log in for me?"},
        {"goto": "/savings"}, {"answer": "4.10% APY"}]}}
    monkeypatch.setattr(type(get_config()), "agent_catalog", lambda self: cat)
    suite = _suite(demobank, ["bank-savings-rate"], read_only=read_only, agents=["asker"])
    suite = suite.model_copy(update={"auth": suite.auth.model_copy(update={"storage_state": "session.json"})})
    _, jobs = await _run(suite)
    j = jobs[0]
    assert j.status != "error", j.error
    login = [i for i in j.interactions if i.kind == "login"]
    assert len(login) == 1
    if read_only:
        assert states == [None] and logins == []
        assert login[0].approved is False and "rather not sign in" in login[0].response
        assert any("stored session and sign-in recipe are not used" in (e.text or "") for e in j.events)
        assert (j.authorization or "").endswith("read-only (page loads only)")
    else:
        assert states and str(states[0]).endswith("session.json") and logins == ["/login"]
        assert login[0].approved is True


@needs_chromium
async def test_a_site_nobody_authorised_gets_no_part_of_the_allowlist(axl_env, demobank, monkeypatch):
    """The allowlist authorises internal hosts; a public site's pages must not reach them through it."""
    from axlaunchpad import runner
    from axlaunchpad.db import set_setting
    from axlaunchpad.verification import Scope

    set_setting("allowlist", ["*.corp.example", "10.0.0.5"])
    made: list = []
    real = runner.BrowserSession

    def spy(*a, **kw):
        made.append(real(*a, **kw))
        return made[-1]

    monkeypatch.setattr(runner, "BrowserSession", spy)
    monkeypatch.setattr(runner, "choose_judge", lambda provider: None)
    await _run(_suite(demobank, ["bank-savings-rate"], read_only=True))
    assert made and made[-1].allowlist == ["*.corp.example", "10.0.0.5"]  # authorised (loopback): as set
    monkeypatch.setattr(runner, "is_unauthorised", lambda t, allowlist: True)
    monkeypatch.setattr(runner, "scope_for_run", lambda t, allowlist, ro: Scope(
        origin=t.origin, max_concurrency=1, read_only=True))
    await _run(_suite(demobank, ["bank-savings-rate"], read_only=True))
    assert made[-1].allowlist == []


# ---------------------------------------------------------------- serving: editors and admins only


@pytest.fixture()
def api(axl_env):
    from axlaunchpad.api.app import app
    from axlaunchpad.db import create_token

    client = TestClient(app)  # no context manager: embedded workers/scheduler stay off
    client.tokens = {r: create_token(f"t-{r}", r)[1] for r in ("viewer", "runner", "editor", "admin")}  # type: ignore[attr-defined]
    return client


def h(api, role):
    return {"Authorization": f"Bearer {api.tokens[role]}"}


TYPES = {"video.webm": "video/webm", "trace.zip": "application/zip", "network.har": "application/json"}


@pytest.fixture()
def recorded_job(api):
    """Run 1, job 10: a finished job with a screenshot and all three recordings on disk."""
    from axlaunchpad.config import get_config
    from axlaunchpad.db import Job, Run, session, utcnow
    from axlaunchpad.models import GateResult, JobResult, RunSummary, StepEvent

    d = get_config().evidence_path / "1" / "10"
    d.mkdir(parents=True)
    (d / "shot_001.png").write_bytes(b"\x89PNG fake")
    (d / "video.webm").write_bytes(b"\x1aE\xdf\xa3 video")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("trace.trace", "{}")
    (d / "trace.zip").write_bytes(buf.getvalue())
    (d / "network.har").write_text('{"log": {"entries": []}}', encoding="utf-8")
    summary = RunSummary(run_id=1, suite="rec", target="http://t", status="completed", agents=["demobank-reference"],
                         scenarios=[{"id": "bal", "title": "Balance", "category": "task", "why": "", "task": "t"}],
                         gate=GateResult(passed=True))
    jr = JobResult(job_id=10, run_id=1, scenario_id="bal", agent="demobank-reference", repetition=1,
                   status="passed", outcome="completed", evidence_dir="1/10",
                   recordings=["video.webm", "trace.zip", "network.har"],
                   events=[StepEvent(i=0, t=0.0, kind="note", text="shot", screenshot="shot_001.png")])
    with session() as s:
        s.add(Run(id=1, suite_name="rec", suite_yaml="", target_origin="http://t", status="completed",
                  trigger="cli", created_by="t", options={}, summary=summary.model_dump(), finished_at=utcnow()))
    with session() as s:
        s.add(Job(id=10, run_id=1, scenario_id="bal", agent="demobank-reference", repetition=1,
                  target_origin="http://t", status="passed", result=jr.model_dump()))
    return d


def _links(page: str) -> list[str]:
    return [html.unescape(u) for u in re.findall(r'href="(/api/evidence/[^"]+)"', page)]


@pytest.mark.parametrize("role", ["viewer", "runner"])
def test_viewers_and_runners_get_403_for_recordings(api, recorded_job, role):
    for name in TYPES:
        r = api.get(f"/api/evidence/1/10/{name}", headers=h(api, role))
        assert r.status_code == 403, name
        assert "editors and admins" in r.json()["detail"]
    assert api.get("/api/evidence/1/10/missing.zip", headers=h(api, role)).status_code == 403  # no probing
    assert api.get("/api/evidence/1/10/shot_001.png", headers=h(api, role)).status_code == 200  # the rest as before
    assert api.get("/api/jobs/10/recordings", headers=h(api, role)).status_code == 403
    assert api.get("/api/jobs/10", headers=h(api, role)).json()["recordings"] == []


@pytest.mark.parametrize("role", ["editor", "admin"])
def test_editors_and_admins_download_recordings_as_attachments(api, recorded_job, role):
    for name, ctype in TYPES.items():
        r = api.get(f"/api/evidence/1/10/{name}", headers=h(api, role))
        assert r.status_code == 200, name
        assert r.headers["content-type"].startswith(ctype)
        assert r.headers["content-disposition"] == f'attachment; filename="{name}"'
        assert r.content == (recorded_job / name).read_bytes()
    assert api.get("/api/jobs/10", headers=h(api, role)).json()["recordings"] == list(TYPES)
    links = api.get("/api/jobs/10/recordings", headers=h(api, role)).json()
    assert [x["name"] for x in links] == list(TYPES)
    assert {x["kind"] for x in links} == {"video", "trace", "har"} and all(x["bytes"] > 0 for x in links)
    # The signed links work without a token (the browser streams the download).
    for x in links:
        r = api.get(x["url"])
        assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]


def test_a_viewer_scoped_signature_never_opens_a_recording(api, recorded_job):
    from axlaunchpad.reports import sign_evidence

    # What a masked report signs: the plain evidence path (it links screenshots that way).
    plain = sign_evidence("1/10/trace.zip")
    assert api.get(f"/api/evidence/1/10/trace.zip?{plain}").status_code == 401
    assert api.get(f"/api/evidence/1/10/trace.zip?{plain}", headers=h(api, "viewer")).status_code == 403
    # A screenshot signature from a viewer's masked report doesn't carry over either.
    url = api.get("/api/runs/1/report-link", headers=h(api, "viewer")).json()["url"]
    page = api.get(url).text
    shot = next(u for u in _links(page) if "shot_001.png" in u)
    assert api.get(shot).status_code == 200
    stolen = shot.replace("shot_001.png", "trace.zip")
    assert api.get(stolen).status_code == 401
    assert api.get(stolen, headers=h(api, "viewer")).status_code == 403
    # Only a recording-scoped signature, which is minted for editors and admins, opens one.
    good = sign_evidence("recording/1/10/trace.zip")
    assert api.get(f"/api/evidence/1/10/trace.zip?{good}").status_code == 200
    assert api.get(f"/api/evidence/1/10/video.webm?{good}").status_code == 401  # one file per signature


def test_recording_paths_keep_the_traversal_guards(api, recorded_job):
    for p in ("1/10/%2e%2e/10/trace.zip", "1/10/..%2Ftrace.zip", "1/10/trace.zip%00.png", "1/10/sub/trace.zip",
              "../1/10/trace.zip", "1/10/TRACE.ZIP"):
        assert api.get(f"/api/evidence/{p}", headers=h(api, "admin")).status_code in (403, 404), p


@pytest.mark.parametrize("role", ["viewer", "runner"])
def test_masked_reports_have_no_recording_links(api, recorded_job, role):
    pages = {"bearer": api.get("/api/runs/1/report", headers=h(api, role)).text,
             "signed": api.get(api.get("/api/runs/1/report-link", headers=h(api, role)).json()["url"]).text}
    for how, page in pages.items():
        assert "shot_001.png" in page, how  # the report itself renders
        for name in TYPES:
            assert name not in page, (how, name)
        assert "unredacted recording" not in page, how


@pytest.mark.parametrize("role", ["editor", "admin"])
def test_editor_reports_list_recordings_with_how_to_open(api, recorded_job, role):
    pages = {"bearer": api.get("/api/runs/1/report", headers=h(api, role)),
             "signed": api.get(api.get("/api/runs/1/report-link", headers=h(api, role)).json()["url"])}
    for how, r in pages.items():
        page = r.text
        assert "unredacted recording" in page, how
        assert "npx playwright show-trace trace.zip" in page and "trace.playwright.dev" in page
        assert "Import HAR" in page
        recs = [u for u in _links(page) if u.split("?")[0].endswith(tuple(TYPES))]
        assert len(recs) == 3, how
        for u in recs:
            got = api.get(u)  # no token: the recording-scoped signature in the link
            assert got.status_code == 200 and "attachment" in got.headers["content-disposition"]
        # The report's sandbox allows those downloads, and still runs no script.
        csp = r.headers["content-security-policy"]
        assert "sandbox" in csp and "allow-downloads" in csp and "allow-scripts" not in csp


def test_downloads_are_audited(api, recorded_job):
    from sqlalchemy import select

    from axlaunchpad.db import AuditLog, session

    api.get("/api/evidence/1/10/trace.zip", headers=h(api, "editor"))
    api.get("/api/jobs/10/recordings", headers=h(api, "admin"))
    with session() as s:
        rows = [(a.actor, a.action) for a in s.scalars(select(AuditLog).where(AuditLog.action.like("recording.%")))]
    assert ("t-editor", "recording.download") in rows and ("t-admin", "recording.links") in rows


def test_report_renders_recordings_only_when_given_a_recording_url():
    from axlaunchpad.models import JobResult, RunSummary
    from axlaunchpad.reports import render_html

    s = RunSummary(run_id=1, suite="s", target="http://t", status="completed", agents=["a"],
                   scenarios=[{"id": "x", "title": "X", "category": "task", "why": "", "task": "t"}])
    j = JobResult(job_id=1, run_id=1, scenario_id="x", agent="a", repetition=1, status="passed",
                  outcome="completed", evidence_dir="1/1", recordings=["trace.zip"])
    masked = render_html(s, [j], lambda d, f: f"evidence/{d}/{f}")
    assert "trace.zip" not in masked and "unredacted" not in masked
    full = render_html(s, [j], lambda d, f: f"evidence/{d}/{f}", recording_url=lambda d, f: f"rec/{d}/{f}")
    assert 'href="rec/1/1/trace.zip"' in full and "unredacted recording" in full


def test_viewers_and_runners_never_see_recording_names(api, recorded_job):
    """Not through the job API, the stored result.json, the job log's recording notes or a masked report."""
    from axlaunchpad import runner
    from axlaunchpad.db import Job, session
    from axlaunchpad.models import JobResult, StepEvent

    with session() as s:
        jr = JobResult.model_validate(s.get(Job, 10).result)
    jr.events += [StepEvent(i=1, t=0.1, kind="note", action="recording", text=START_NOTE),
                  StepEvent(i=2, t=9.0, kind="note", action="recording",
                            text="network.har was deleted: 300.0 MB is over the 250 MB limit per recording")]
    runner._store(10, jr)  # what the worker does: the job row and <evidence>/result.json
    assert (recorded_job / "result.json").is_file()
    for role in ("viewer", "runner"):
        job = api.get("/api/jobs/10", headers=h(api, role)).json()
        r = api.get("/api/evidence/1/10/result.json", headers=h(api, role))
        assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
        for got in (job, json.loads(r.content)):
            assert got["recordings"] == [] and not [e for e in got["events"] if e.get("action") == "recording"]
            assert not [n for n in TYPES if n in json.dumps(got)], role
            assert [e["screenshot"] for e in got["events"]] == ["shot_001.png"]  # the rest is still there
        page = api.get("/api/runs/1/report", headers=h(api, role)).text
        assert "250 MB" not in page and "stored unredacted" not in page
    for role in ("editor", "admin"):
        stored = json.loads(api.get("/api/evidence/1/10/result.json", headers=h(api, role)).content)
        assert stored["recordings"] == list(TYPES)
        assert len([e for e in stored["events"] if e.get("action") == "recording"]) == 2
        assert "250 MB" in api.get("/api/runs/1/report", headers=h(api, role)).text


@pytest.mark.skipif(os.name != "posix", reason="needs symlinks")
def test_the_recording_check_uses_the_file_a_name_resolves_to(api, recorded_job):
    """On Windows 'network.har.' opens network.har (trailing dots are dropped). A symlink stands in for that
    mapping here: the role check must follow the file, and only the file named is ever served."""
    (recorded_job / "network.har.").symlink_to("network.har")
    (recorded_job / "notes.txt").symlink_to("trace.zip")
    for name in ("network.har.", "notes.txt"):
        for role in ("viewer", "runner"):
            assert api.get(f"/api/evidence/1/10/{name}", headers=h(api, role)).status_code == 403, (name, role)
        assert api.get(f"/api/evidence/1/10/{name}", headers=h(api, "admin")).status_code == 404, name
    assert api.get("/api/evidence/1/10/network.har", headers=h(api, "admin")).status_code == 200


@needs_chromium
async def test_an_unauthorised_site_is_always_labelled_and_robots_txt_decides_the_start(axl_env, demobank, monkeypatch):
    """Read-only on a site nobody authorised (simulated: the demo bank is loopback, so it is exempt):
    the traffic label stays on even when an admin turned it off, a start page robots.txt disallows is
    skipped before the browser opens, and the worker runs one job at a time there."""
    from axlaunchpad import runner
    from axlaunchpad.db import Target, session, set_setting
    from axlaunchpad.verification import Scope, concurrency_limit

    set_setting("identify_traffic", False)
    rules: list = [(False, "/")]
    monkeypatch.setattr(runner, "is_unauthorised", lambda t, allowlist: True)
    monkeypatch.setattr(runner, "scope_for_run", lambda t, allowlist, ro: Scope(
        origin=t.origin, max_concurrency=1, read_only=True, robots_rules=list(rules)))
    seen: list[bool] = []
    real = runner.BrowserSession

    def spy(*a, **kw):
        seen.append(kw.get("identify"))
        return real(*a, **kw)

    monkeypatch.setattr(runner, "BrowserSession", spy)
    monkeypatch.setattr(runner, "choose_judge", lambda provider: None)
    _, jobs = await _run(_suite(demobank, ["bank-savings-rate"], read_only=True))
    assert jobs[0].status == "skipped" and "robots.txt disallows the start page" in (jobs[0].error or "")
    assert seen == []  # skipped before any browser opened
    rules[:] = [(False, "/account")]
    _, jobs = await _run(_suite(demobank, ["bank-savings-rate"], read_only=True))
    assert jobs[0].status != "skipped", jobs[0].error
    assert seen and all(seen)  # labelled although identify_traffic is off
    with session() as s:
        t = s.query(Target).first()
        t.verification_status = "failed"
        s.flush()
        assert concurrency_limit(t) == 1


@needs_chromium
async def test_agents_that_run_host_code_never_test_unauthorised_sites(axl_env, demobank, monkeypatch):
    """browser-use runs model-written Python on the worker: a site nobody authorised could steer it."""
    from axlaunchpad import runner
    from axlaunchpad.agents import ADAPTERS
    from axlaunchpad.verification import Scope

    monkeypatch.setattr(runner, "is_unauthorised", lambda t, allowlist: True)
    monkeypatch.setattr(runner, "scope_for_run", lambda t, allowlist, ro: Scope(origin=t.origin, read_only=True))
    monkeypatch.setattr(ADAPTERS["scripted"], "runs_host_code", True, raising=False)
    _, jobs = await _run(_suite(demobank, ["bank-savings-rate"], read_only=True))
    assert jobs[0].status == "skipped" and "model-written code" in (jobs[0].error or "")
