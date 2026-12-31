# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Which sites a run may test, and how much it may do there: the header proof, admin attestation,
strict mode, read-only runs on unverified sites and robots.txt (docs/PROTECTIONS.md)."""

from __future__ import annotations

import asyncio
import threading
import time
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

PUBLIC = "https://8.8.8.8"  # a public IP literal: no DNS lookup needed in tests


@pytest.fixture
def offline(monkeypatch):
    """No network: ownership checks find no proof."""
    import axlaunchpad.api.app  # noqa: F401 - import first, so no module keeps the fake after this test
    import axlaunchpad.cli  # noqa: F401
    from axlaunchpad import verification as v

    monkeypatch.setattr(v, "check_target", lambda origin, token, allowlist: v.VerificationResult(
        "failed", None, "no proof (test)", v.Scope(origin=origin)))
    v._ROBOTS_CACHE.clear()
    yield v
    v._ROBOTS_CACHE.clear()


@pytest.fixture
def strict(monkeypatch):
    from axlaunchpad.config import reset_config_cache

    monkeypatch.setenv("AXL_REQUIRE_OWNERSHIP_PROOF", "1")
    reset_config_cache()
    yield
    reset_config_cache()


class _Site:
    """A tiny local site whose responses the test sets."""

    def __init__(self):
        self.routes: dict[str, tuple[int, dict[str, str], bytes]] = {}
        self.seen: list[tuple[str, dict[str, str]]] = []  # (path, request headers, lower-case names)
        site = self

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                site.seen.append((self.path, {k.lower(): val for k, val in self.headers.items()}))
                status, headers, body = site.routes.get(self.path, (404, {}, b"not found"))
                self.send_response(status)
                for k, val in headers.items():
                    self.send_header(k, val)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.origin = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def site():
    s = _Site()
    yield s
    s.close()


# ---------------------------------------------------------------- robots.txt


def test_robots_rules_for_our_token_win_over_star():
    from axlaunchpad.verification import parse_robots, robots_allows

    rules = parse_robots("User-agent: *\nDisallow: /\n\nUser-agent: AXLaunchpad\nDisallow: /account\n")
    assert robots_allows(rules, "/rates")
    assert not robots_allows(rules, "/account/summary")
    star = parse_robots("User-agent: GPTBot\nDisallow: /\n\nUser-agent: *\nDisallow: /private\n")
    assert robots_allows(star, "/rates") and not robots_allows(star, "/private/x")


def test_robots_longest_match_tie_wildcards_and_anchor():
    from axlaunchpad.verification import parse_robots, robots_allows

    rules = parse_robots("User-agent: *\nDisallow: /a\nAllow: /a/public\nDisallow: /*.pdf$\nAllow: /b\nDisallow: /b\n"
                         "Disallow:\n")
    assert not robots_allows(rules, "/a/x") and robots_allows(rules, "/a/public/1")
    assert not robots_allows(rules, "/docs/fees.pdf") and robots_allows(rules, "/docs/fees.pdf?v=2")
    assert robots_allows(rules, "/b/page")  # same length: Allow wins
    assert robots_allows(rules, "/robots.txt")
    assert parse_robots("User-agent: *\nDisallow:\n") == []  # empty Disallow = allow everything


def test_robots_hostile_pattern_is_fast():
    from axlaunchpad.verification import robots_allows

    rules = [(False, "/" + "*a" * 200 + "$")]
    t = time.monotonic()
    assert robots_allows(rules, "/" + "a" * 2000 + "b")
    assert time.monotonic() - t < 0.5


def test_robots_txt_with_a_byte_order_mark_is_respected(site, offline):
    """Notepad and IIS save robots.txt with a UTF-8 BOM; it must not hide the first User-agent group."""
    v = offline
    assert v.parse_robots("﻿User-agent: *\nDisallow: /\n") == [(False, "/")]
    ours = v.parse_robots("﻿User-agent: AXLaunchpad\nDisallow: /\n\nUser-agent: *\nAllow: /\n")
    assert ours == [(False, "/")]  # the group for our token still wins
    site.routes["/robots.txt"] = (200, {}, "﻿User-agent: *\nDisallow: /\n".encode())
    rules, _ = v.fetch_robots(site.origin)
    assert rules == [(False, "/")]
    assert not v.Scope(origin=site.origin, read_only=True, robots_rules=rules).allows_url(site.origin + "/accounts")


def test_robots_paths_are_compared_percent_encoded_rfc9309():
    from axlaunchpad.verification import Scope, parse_robots, robots_allows

    def blocked(rule: str, url: str) -> bool:
        rules = parse_robots(f"User-agent: *\n{rule}\n")
        return not Scope(origin="https://bank.example", read_only=True, robots_rules=rules).allows_url(url)

    assert blocked("Disallow: /über-uns", "https://bank.example/%C3%BCber-uns")  # raw UTF-8 vs the browser's URL
    assert blocked("Disallow: /Konto%C3%BCbersicht", "https://bank.example/Konto%c3%bcbersicht")  # hex case
    assert blocked("Disallow: /%7Euser/", "https://bank.example/~user/profile")  # encoded unreserved character
    assert blocked("Disallow: /~user/", "https://bank.example/%7euser/x")
    assert blocked("Disallow: /a b", "https://bank.example/a%20b")
    assert not blocked("Disallow: /über-uns", "https://bank.example/uber-uns")
    # Reserved characters keep their meaning: an encoded '/' is not a path separator, and '*' / '$' still work.
    assert not blocked("Disallow: /a/b", "https://bank.example/a%2Fb")
    rules = parse_robots("User-agent: *\nDisallow: /*.pdf$\nDisallow: /fr/über*\n")
    assert not robots_allows(rules, "/docs/fees.pdf") and robots_allows(rules, "/docs/fees.pdf?x=1")
    assert not robots_allows(rules, "/fr/%C3%BCber-nous") and robots_allows(rules, "/robots.txt")


def test_robots_rules_cover_every_request_to_the_site_not_only_page_loads():
    from axlaunchpad.verification import Scope

    s = Scope(origin="https://8.8.8.8", read_only=True, robots_rules=[(False, "/api/")])
    assert s.robots_disallows("https://8.8.8.8/api/private?x=1")
    assert not s.robots_disallows("https://8.8.8.8/rates")
    assert not s.robots_disallows("https://cdn.example/api/x")  # another site's robots.txt isn't ours to apply
    assert not s.robots_disallows("data:text/plain,x") and not s.robots_disallows("not a url")
    assert not Scope(origin="https://8.8.8.8").robots_disallows("https://8.8.8.8/api/x")  # no robots rules


def test_fetch_robots_statuses(site, offline):
    v = offline
    site.routes["/robots.txt"] = (200, {}, b"User-agent: *\nDisallow: /x\n")
    rules, _ = v.fetch_robots(site.origin)
    assert rules == [(False, "/x")]
    v._ROBOTS_CACHE.clear()
    site.routes["/robots.txt"] = (404, {}, b"")
    assert v.fetch_robots(site.origin)[0] == []  # missing robots.txt: no rules
    v._ROBOTS_CACHE.clear()
    site.routes["/robots.txt"] = (503, {}, b"")
    rules, note = v.fetch_robots(site.origin)
    assert rules is None and "disallowed" in note  # unreachable: assume everything is disallowed
    v._ROBOTS_CACHE.clear()
    site.routes["/robots.txt"] = (301, {"Location": "https://elsewhere.example/robots.txt"}, b"")
    assert v.fetch_robots(site.origin)[0] is None  # never follow to another site
    v._ROBOTS_CACHE.clear()
    site.routes["/robots.txt"] = (301, {"Location": "/r2"}, b"")
    site.routes["/r2"] = (200, {}, b"User-agent: *\nDisallow: /y\n")
    assert v.fetch_robots(site.origin)[0] == [(False, "/y")]


def test_scope_applies_robots_rules():
    from axlaunchpad.verification import Scope, scope_for_target

    s = Scope(origin="https://8.8.8.8", read_only=True, robots_rules=[(False, "/login")])
    assert s.allows_url("https://8.8.8.8/rates") and not s.allows_url("https://8.8.8.8/login?next=/")

    class T:
        origin = "https://8.8.8.8"
        scope = s.to_dict()

    again = scope_for_target(T())
    assert again.read_only and again.robots_rules == [(False, "/login")]


# ---------------------------------------------------------------- header proof


def test_verification_header(site):
    from axlaunchpad.verification import _header_has_token

    site.routes["/"] = (200, {"AX-Launchpad-Verify": "other, axl-verify=tok-123456789012"}, b"ok")
    assert _header_has_token(site.origin, "tok-123456789012")
    assert not _header_has_token(site.origin, "tok-wrong")
    site.routes["/"] = (302, {"Location": "/home", "AX-Launchpad-Verify": "tok-123456789012"}, b"")
    assert _header_has_token(site.origin, "tok-123456789012")  # an edge rule on every response covers redirects
    site.routes["/"] = (200, {"AX-Launchpad-Verify": "tök"}, b"ok")
    assert not _header_has_token(site.origin, "tok-123456789012")  # non-ASCII value: no crash


def test_verification_and_robots_fetches_are_labelled(site, offline):
    """They go to sites nobody has authorised yet, so they carry the traffic label like everything else."""
    from axlaunchpad import RUN_HEADER
    from axlaunchpad.verification import _fetch_well_known, _header_has_token

    site.routes["/"] = (200, {}, b"ok")
    _fetch_well_known(site.origin)
    _header_has_token(site.origin, "tok-123456789012")
    offline.fetch_robots(site.origin)
    got = {path: (h.get("user-agent", ""), h.get(RUN_HEADER.lower())) for path, h in site.seen}
    assert set(got) == {"/.well-known/ax-launchpad.json", "/", "/robots.txt"}
    for path, (ua, run) in got.items():
        assert "AXLaunchpad/" in ua and "python-httpx" not in ua, path
        assert run == ("robots" if path == "/robots.txt" else "verify"), path


def test_read_only_runs_do_not_re_verify_an_unverified_site_every_time(axl_env, offline, monkeypatch):
    from axlaunchpad.db import Target, session

    v = offline
    calls: list[str] = []
    real = v.check_target
    monkeypatch.setattr(v, "check_target", lambda origin, token, allowlist: calls.append(origin) or real(
        origin, token, allowlist))
    v.get_or_create_target(PUBLIC, None, "cli:sam", [], read_only=True)
    v.get_or_create_target(PUBLIC, None, "cli:sam", [], read_only=True)
    assert len(calls) == 1  # created and checked once; the next read-only run doesn't fetch the proof again
    v.get_or_create_target(PUBLIC, None, "cli:sam", [])
    assert len(calls) == 2  # a run that needs authorisation always looks again
    with session() as s:
        t = s.query(Target).filter(Target.origin == PUBLIC).one()
        t.scope = {**t.scope, "checked_at": (v.utcnow() - v.VERIFY_RECHECK - timedelta(seconds=1)).isoformat() + "Z"}
    v.get_or_create_target(PUBLIC, None, "cli:sam", [], read_only=True)
    assert len(calls) == 3  # and a read-only run does once the last check is old


def test_non_ascii_well_known_token_does_not_crash():
    from axlaunchpad.verification import _same_token

    assert not _same_token("tök☃", "tok")
    assert _same_token(" tok ", "tok")


def test_instructions_offer_every_route(axl_env):
    from axlaunchpad.verification import instructions

    ins = instructions(PUBLIC, "tok-123456789012")
    assert "AX-Launchpad-Verify: tok-123456789012" in ins["header"]
    assert ins["attest"].startswith("axl attest") and "--read-only" in ins["read_only"]


def test_strict_mode_offers_only_proof(axl_env, strict):
    from axlaunchpad.verification import instructions

    ins = instructions(PUBLIC, "tok-123456789012")
    assert ins["attest"] == "" and ins["read_only"] == "" and ins["header"]


# ---------------------------------------------------------------- attestation


def test_attestation_authorises_audits_and_expires(axl_env, offline):
    from sqlalchemy import select

    from axlaunchpad.db import AuditLog, Target, session

    v = offline
    with pytest.raises(ValueError, match="reason"):
        v.attest_target(PUBLIC, "cli:sam", "ok")
    with pytest.raises(ValueError, match="days"):
        v.attest_target(PUBLIC, "cli:sam", "CHG-1234 approved by perimeter lead", days=91)
    t = v.attest_target(PUBLIC, "cli:sam", "CHG-1234 approved by perimeter lead", days=30, paths=["/login"])
    assert t.verification_status == "attested"
    assert v.is_target_usable(t, []) == (True, "")
    assert v.scope_for_target(t).allowed_paths == ["/login"]
    text = v.authorization_text(t, [], read_only=False)
    assert "attested by cli:sam" in text and "CHG-1234" in text and "ownership not proven" in text
    with session() as s:
        actions = [a.action for a in s.scalars(select(AuditLog))]
    assert "target.attested" in actions
    # Re-verifying without proof keeps the attestation; get_or_create_target doesn't wipe it.
    again = v.get_or_create_target(PUBLIC, None, "cli:sam", [])
    assert again.verification_status == "attested"
    with session() as s:
        row = s.scalar(select(Target).where(Target.origin == PUBLIC))
        row.expires_at = v.utcnow() - timedelta(seconds=1)
        expired = s.get(Target, row.id)
        s.expunge(expired)
    ok, why = v.is_target_usable(expired, [])
    assert not ok and "expired" in why


def test_attestation_refused_for_internal_hosts_and_in_strict_mode(axl_env, offline, monkeypatch):
    v = offline
    with pytest.raises(ValueError, match="allowlist"):
        v.attest_target("http://10.1.2.3", "cli:sam", "CHG-1234 approved by perimeter lead")
    t = v.attest_target(PUBLIC, "cli:sam", "CHG-1234 approved by perimeter lead")
    from axlaunchpad.config import reset_config_cache

    monkeypatch.setenv("AXL_REQUIRE_OWNERSHIP_PROOF", "true")
    reset_config_cache()
    ok, why = v.is_target_usable(t, [])
    assert not ok and "require_ownership_proof" in why
    with pytest.raises(ValueError, match="require_ownership_proof"):
        v.attest_target("https://1.1.1.1", "cli:sam", "CHG-1234 approved by perimeter lead")
    reset_config_cache()


def test_revoke_attestation(axl_env, offline):
    v = offline
    v.attest_target(PUBLIC, "cli:sam", "CHG-1234 approved by perimeter lead")
    assert v.revoke_attestation(PUBLIC, "cli:sam")
    t = v.get_or_create_target(PUBLIC, None, "cli:sam", [])
    assert not v.is_target_usable(t, [])[0]
    assert not v.revoke_attestation(PUBLIC, "cli:sam")


# ---------------------------------------------------------------- read-only runs


def test_unverified_public_site_is_usable_only_read_only(axl_env, offline, monkeypatch):
    v = offline
    t = v.get_or_create_target(PUBLIC, None, "cli:sam", [])
    assert not v.is_target_usable(t, [])[0]
    ok, why = v.is_target_usable(t, [], read_only=True)
    assert ok and why.startswith("read-only")
    monkeypatch.setattr(v, "fetch_robots", lambda origin: ([(False, "/account")], "1 rule"))
    scope = v.scope_for_run(t, [], read_only=True)
    assert scope.read_only and scope.max_concurrency == 1 and not scope.allows_url(PUBLIC + "/account")
    monkeypatch.setattr(v, "fetch_robots", lambda origin: (None, "robots.txt could not be read"))
    with pytest.raises(ValueError, match="robots"):
        v.scope_for_run(t, [], read_only=True)
    assert "not verified: read-only" in v.authorization_text(t, [], read_only=True)


def test_internal_hosts_still_need_the_allowlist_read_only(axl_env, offline):
    v = offline
    t = v.get_or_create_target("http://10.1.2.3", None, "cli:sam", [])
    assert not v.is_target_usable(t, [], read_only=True)[0]


def test_strict_mode_refuses_read_only_on_unverified(axl_env, offline, strict):
    v = offline
    t = v.get_or_create_target(PUBLIC, None, "cli:sam", [])
    ok, why = v.is_target_usable(t, [], read_only=True)
    assert not ok and "require_ownership_proof" in why


def test_verified_site_read_only_keeps_its_scope(axl_env):
    from axlaunchpad.db import Target
    from axlaunchpad.verification import scope_for_run

    t = Target(origin=PUBLIC, base_url=PUBLIC, name="x", token="t", verification_status="verified",
               verification_method="dns", scope={"allowed_paths": ["/shop"], "max_concurrency": 4})
    s = scope_for_run(t, [], read_only=True)
    assert s.read_only and s.allowed_paths == ["/shop"] and s.max_concurrency == 4 and not s.robots_rules


def test_banking_pack_splits_into_read_and_write_journeys():
    from importlib.resources import files

    import yaml

    from axlaunchpad.spec import Scenario
    from axlaunchpad.verification import scenario_writes

    pack = yaml.safe_load((files("axlaunchpad") / "packs" / "banking.yaml").read_text(encoding="utf-8"))
    scs = [Scenario.model_validate(s) for s in pack["scenarios"]]
    writes = {s.id: scenario_writes(s) for s in scs}
    assert sorted(i for i, w in writes.items() if not w) == [
        "bank-branch-hours", "bank-card-fees", "bank-savings-disclosure", "bank-savings-rate", "bank-site-access"]
    assert writes["bank-transfer"] == "it signs in"


def test_run_refusal_lists_every_route(axl_env, offline):
    from axlaunchpad.orchestrator import RunRefused, create_run
    from axlaunchpad.spec import parse_suite

    suite = parse_suite(f"suite: s\ntarget: {{base_url: '{PUBLIC}'}}\nagents: [fetcher]\n"
                        "scenarios: [{id: a, task: find the rate}]\n")
    with pytest.raises(RunRefused) as e:
        create_run(suite, "cli:sam")
    msg = str(e.value)
    for want in ("DNS:", "File:", "Header:", "Attest:", "--read-only"):
        assert want in msg


def test_read_only_run_skips_writing_journeys_and_records_authorization(axl_env, offline):
    from axlaunchpad.db import Job, Run, session
    from axlaunchpad.orchestrator import create_run, plan
    from axlaunchpad.spec import parse_suite

    suite = parse_suite(
        f"suite: s\ntarget: {{base_url: '{PUBLIC}', read_only: true}}\nagents: [fetcher]\n"
        "auth: {login: {url: /login, steps: [{click: {selector: '#go'}}]}}\n"
        "scenarios:\n  - {id: rate, task: find the rate}\n  - {id: pay, auth: session, task: pay a bill}\n")
    p = plan(suite)
    assert any("read-only run: 1 journey" in w and "pay" in w for w in p.warnings)
    run_id = create_run(suite, "cli:sam")
    with session() as s:
        run = s.get(Run, run_id)
        assert run.options["read_only"] is True
        assert "not verified: read-only" in run.options["authorization"]
        assert s.query(Job).filter(Job.run_id == run_id).count() >= 1


def test_read_only_plan_says_the_suites_sign_in_is_not_used(axl_env, offline):
    from axlaunchpad.orchestrator import plan
    from axlaunchpad.spec import parse_suite

    text = (f"suite: s\ntarget: {{base_url: '{PUBLIC}', read_only: {{ro}}}}\nagents: [fetcher]\n"
            "auth: {storage_state: prod-session.json, login: {url: /login, steps: [{click: {selector: '#go'}}]}}\n"
            "scenarios: [{id: rate, task: find the rate}]\n")
    warned = [w for w in plan(parse_suite(text.replace("{ro}", "true"))).warnings if "not used" in w]
    assert warned and "auth.storage_state" in warned[0] and "auth.login" in warned[0]
    assert not [w for w in plan(parse_suite(text.replace("{ro}", "false"))).warnings if "not used" in w]


SETUP_SUITE = (f"suite: s\ntarget: {{base_url: '{PUBLIC}'}}\nagents: [fetcher]\nscenarios:\n"
               "  - {id: reset, start: /help, task: find help, setup: [{http: {method: POST, path: /api/admin/reset}}],"
               " teardown: [{http: {method: DELETE, path: /api/customers/42}}]}\n")


def test_setup_and_teardown_requests_stay_inside_the_attested_paths(axl_env, offline):
    from axlaunchpad.spec import parse_suite
    from axlaunchpad.verification import Scope, steps_outside_scope

    sc = parse_suite(SETUP_SUITE).scenarios[0]
    assert steps_outside_scope(sc, Scope(origin=PUBLIC, allowed_paths=["/help"])) == [
        "POST /api/admin/reset", "DELETE /api/customers/42"]
    assert steps_outside_scope(sc, Scope(origin=PUBLIC, allowed_paths=["/help", "/api"])) == []
    assert steps_outside_scope(sc, Scope(origin=PUBLIC)) == []  # no declared limit: the whole origin


async def test_a_job_never_sends_setup_requests_outside_the_attested_paths(axl_env, offline, monkeypatch):
    import httpx

    from axlaunchpad.db import Run, session
    from axlaunchpad.orchestrator import create_run, jobs_for_run
    from axlaunchpad.spec import parse_suite
    from axlaunchpad.worker import worker_loop

    sent: list[str] = []
    monkeypatch.setattr(httpx.AsyncClient, "stream", lambda self, method, url, **kw: sent.append(url))
    offline.attest_target(PUBLIC, "cli:sam", "CHG-77 approved: help pages only", days=7, paths=["/help"])
    run_id = create_run(parse_suite(SETUP_SUITE), "cli:sam")
    with session() as s:
        warnings = s.get(Run, run_id).options["warnings"]
    assert any("outside the paths" in w and "reset (POST /api/admin/reset" in w for w in warnings), warnings
    await worker_loop(concurrency=1, only_run=run_id)
    job = jobs_for_run(run_id)[0]
    assert job.status == "skipped" and "outside the target's authorised paths" in (job.error or "")
    assert sent == []


async def test_the_report_says_what_the_jobs_actually_ran_under(axl_env, offline, monkeypatch):
    """Attested when the run was created, revoked before its job ran: the job ran as an unauthorised read-only
    run, and the report must say so (and flag the change), not repeat the attestation."""
    from axlaunchpad.db import Run, session
    from axlaunchpad.models import RunSummary
    from axlaunchpad.orchestrator import create_run, jobs_for_run
    from axlaunchpad.reports import render_markdown
    from axlaunchpad.spec import parse_suite
    from axlaunchpad.worker import worker_loop

    v = offline
    monkeypatch.setattr(v, "fetch_robots", lambda origin: ([], "no rules (test)"))
    v.attest_target(PUBLIC, "alice-admin", "CHG-1234 approved by the channels lead")
    # The journey signs in, so the read-only job is skipped once its authorisation is settled: nothing to fetch.
    suite = parse_suite(f"suite: s\ntarget: {{base_url: '{PUBLIC}', read_only: true}}\nagents: [fetcher]\n"
                        "scenarios: [{id: pay, auth: session, task: pay a bill}]\n")
    run_id = create_run(suite, "cli:sam")
    with session() as s:
        assert "attested by alice-admin" in s.get(Run, run_id).options["authorization"]
    v.revoke_attestation(PUBLIC, "bob-admin")
    await worker_loop(concurrency=1, only_run=run_id)
    job = jobs_for_run(run_id)[0]
    assert job.status == "skipped" and (job.authorization or "").startswith("not verified: read-only")
    with session() as s:
        summary = RunSummary.model_validate(s.get(Run, run_id).summary)
    assert summary.authorization.startswith("not verified: read-only")
    assert any("authorisation changed after this run was created" in w and "alice-admin" in w
               for w in summary.warnings)
    assert "Authorised by: not verified: read-only" in render_markdown(summary)


def test_the_authorisation_line_reflects_every_job():
    from axlaunchpad.models import JobResult
    from axlaunchpad.orchestrator import run_authorization

    def job(i: int, auth: str | None) -> JobResult:
        return JobResult(job_id=i, run_id=1, scenario_id="a", agent="x", repetition=1, status="passed",
                         outcome="completed", authorization=auth)

    assert run_authorization("DNS TXT record (ownership proven)", [job(1, None)]) == (
        "DNS TXT record (ownership proven)", [])  # no job ran: what the run was created under
    assert run_authorization("A", [job(1, "A"), job(2, "A")]) == ("A", [])
    text, warn = run_authorization("A", [job(1, "A"), job(2, "B")])
    assert text == "jobs ran under different authorisations: (1) A / (2) B" and warn


# ---------------------------------------------------------------- the allowlist and other sites' pages


def _routing(monkeypatch, origin: str, allowlist: list[str], **scope):
    """A browser session's request rules, without a browser: corp.example and 10.0.0.5 are internal."""
    from axlaunchpad import browser
    from axlaunchpad.verification import Scope

    monkeypatch.setattr(browser, "is_private_host", lambda h: h.endswith(".corp.example") or h == "10.0.0.5")
    sess = browser.BrowserSession(browser.BrowserPool(), Scope(origin=origin, **scope), None, "t")  # type: ignore[arg-type]
    sess.allowlist = allowlist

    def allowed(url: str, method: str = "GET", doc: bool = False) -> bool:
        return asyncio.run(sess._request_allowed(url, method, doc))

    return allowed


def test_the_allowlist_never_opens_internal_hosts_to_a_public_sites_pages(monkeypatch):
    allowed = _routing(monkeypatch, PUBLIC, ["*.corp.example", "jira.corp.example", "10.0.0.5"])
    assert not allowed("https://jira.corp.example/internal/admin/purge-cache?all=1")
    assert not allowed("https://wiki.corp.example/")
    assert not allowed("http://10.0.0.5/api/customers")
    assert allowed("https://cdn.example.net/app.js")  # public third-party GETs as before


def test_an_allowlisted_internal_target_may_load_from_other_allowlisted_hosts(monkeypatch):
    allowed = _routing(monkeypatch, "https://uat.corp.example", ["*.corp.example"])
    assert allowed("https://static.corp.example/app.js")
    assert not allowed("http://10.0.0.5/x")  # internal, but not allowlisted
    assert not allowed("https://static.corp.example/", doc=True)  # never a page load outside scope
    assert not allowed("https://static.corp.example/x", method="POST")


def test_an_internal_targets_own_assets_outside_its_paths_load(monkeypatch):
    """A host:port allowlist entry (the documented form) covers the target's own assets outside allowed_paths,
    and only that port."""
    allowed = _routing(monkeypatch, "https://uat.corp.example", ["uat.corp.example:443"], allowed_paths=["/app"])
    assert allowed("https://uat.corp.example/static/app.js")
    assert not allowed("https://uat.corp.example/static/", doc=True)
    assert not allowed("https://uat.corp.example:8443/static/app.js")
    assert not allowed("https://static.corp.example/app.js")


# ---------------------------------------------------------------- API and reports


@pytest.fixture
def api(axl_env, offline):
    from fastapi.testclient import TestClient

    from axlaunchpad.api.app import app
    from axlaunchpad.db import create_token

    client = TestClient(app)
    client.tokens = {r: create_token(f"t-{r}", r)[1] for r in ("viewer", "editor", "admin")}  # type: ignore[attr-defined]
    return client


def _h(api, role):
    return {"Authorization": f"Bearer {api.tokens[role]}"}


def test_only_admins_attest_through_the_api(api):
    t = api.post("/api/targets", json={"name": "public", "base_url": PUBLIC}, headers=_h(api, "editor")).json()
    v = t["verification"]
    assert v["status"] == "failed" and "AX-Launchpad-Verify" in v["instructions"]["header"]
    body = {"reason": "CHG-1234 approved by the channels lead", "days": 14, "paths": ["/help"]}
    assert api.post(f"/api/targets/{t['id']}/attest", json=body, headers=_h(api, "editor")).status_code == 403
    assert api.post(f"/api/targets/{t['id']}/attest", json={"reason": "short"}, headers=_h(api, "admin")).status_code == 422
    r = api.post(f"/api/targets/{t['id']}/attest", json=body, headers=_h(api, "admin"))
    assert r.status_code == 200, r.text
    v = r.json()["verification"]
    assert v["status"] == "attested" and v["attestation"]["reason"] == body["reason"]
    assert "ownership not proven" in v["authorization"] and r.json()["scope"]["allowed_paths"] == ["/help"]
    viewer = api.get(f"/api/targets/{t['id']}", headers=_h(api, "viewer")).json()
    assert viewer["verification"]["attestation"]["by"]  # viewers see who attested, as reports do
    assert api.delete(f"/api/targets/{t['id']}/attest", headers=_h(api, "editor")).status_code == 403
    r = api.delete(f"/api/targets/{t['id']}/attest", headers=_h(api, "admin"))
    assert r.status_code == 200 and r.json()["verification"]["status"] == "pending"
    assert api.delete(f"/api/targets/{t['id']}/attest", headers=_h(api, "admin")).status_code == 409


def test_api_refuses_attestation_in_strict_mode(api, monkeypatch):
    from axlaunchpad.config import reset_config_cache

    t = api.post("/api/targets", json={"name": "public", "base_url": PUBLIC}, headers=_h(api, "editor")).json()
    monkeypatch.setenv("AXL_REQUIRE_OWNERSHIP_PROOF", "1")
    reset_config_cache()
    r = api.post(f"/api/targets/{t['id']}/attest", json={"reason": "CHG-1234 approved by the channels lead"},
                 headers=_h(api, "admin"))
    assert r.status_code == 422 and "require_ownership_proof" in r.json()["detail"]
    assert api.get(f"/api/targets/{t['id']}", headers=_h(api, "viewer")).json()["verification"]["strict"] is True
    reset_config_cache()


def test_reports_say_how_the_run_was_authorised():
    from axlaunchpad.models import RunSummary
    from axlaunchpad.reports import render_html, render_markdown

    s = RunSummary(run_id=1, suite="s", target=PUBLIC, status="completed",
                   authorization="attested by cli:sam on 2026-12-28: CHG-1234 | `x` (ownership not proven)")
    md = render_markdown(s)
    assert "Authorised by: attested by cli:sam" in md and "|" not in md.split("Authorised by:")[1].split("\n")[0]
    html = render_html(s, [], lambda p: p)
    assert "Authorised by: attested by cli:sam" in html


PUBLIC_BANK_FACTS = {"bank_name": "DemoBank", "savings_product_name": "High Yield Savings", "savings_apy": "4.10%",
                     "savings_promo_term": "6 months", "savings_revert_apy": "3.25%", "no_fee_card_name": "Everyday Card",
                     "travel_card_name": "Travel Card", "travel_card_annual_fee": "$95", "branch_name": "Main St",
                     "branch_saturday_close_regex": r"\b1(:00)?\s*p\.?m"}


@pytest.mark.parametrize("read_only", [True, False])
def test_read_only_plan_reports_sign_in_journeys_once_not_as_missing_answers(axl_env, offline, read_only):
    """A read-only test of public pages needs only public answers: the journeys that sign in are reported once,
    by name, as read-only skips, not as a wall of "missing facts" for answers nobody needs to give."""
    from axlaunchpad.orchestrator import plan
    from axlaunchpad.spec import Suite

    suite = Suite.model_validate({"suite": "s", "target": {"base_url": PUBLIC, "read_only": read_only},
                                  "packs": ["banking"], "agents": ["fetcher"], "facts": PUBLIC_BANK_FACTS})
    p = plan(suite)
    missing = [w for w in p.warnings if "missing facts" in w or "facts not provided" in w]
    if read_only:
        assert not missing, p.warnings
        ro = [w for w in p.warnings if w.startswith("read-only run: 7 journey(s)")]
        assert ro and "Pay a bill, confirming before money moves" in ro[0], p.warnings
        assert len(p.scenarios) == 5
    else:  # a full test still says which answers each journey is waiting for
        assert any("bank-pay-bill" in w and "Pay a bill" in w and "payee_name" in w for w in missing), p.warnings


def test_read_only_suite_that_only_writes_says_why_nothing_runs(axl_env, offline):
    from axlaunchpad.orchestrator import plan
    from axlaunchpad.spec import SpecError, Suite

    base = {"suite": "s", "target": {"base_url": PUBLIC, "read_only": True}, "packs": ["banking"],
            "agents": ["fetcher"], "facts": PUBLIC_BANK_FACTS}
    with pytest.raises(SpecError, match="read-only test has nothing to run"):
        plan(Suite.model_validate({**base, "include": ["bank-pay-bill", "bank-transfer"]}))
    with pytest.raises(SpecError, match="bank-pay-bill sign in or submit data, so a read-only test skips them"):
        plan(Suite.model_validate(base), scenarios=["bank-pay-bill"])
    with pytest.raises(SpecError, match="bank-pay-bill needs payee_name"):
        plan(Suite.model_validate({**base, "target": {"base_url": PUBLIC}}), scenarios=["bank-pay-bill"])
