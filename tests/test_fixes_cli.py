# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""CLI, onboarding and CI-integration fixes: init scaffold, exit codes, config errors, markup safety,
signals, demo ports, the demo allowlist, the GitHub Action and examples."""

from __future__ import annotations

import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml
from conftest import free_port, serve_app
from typer.testing import CliRunner

ROOT = Path(__file__).resolve().parents[1]
DEMOBANK_SUITE = ROOT / "examples/suites/demobank.yaml"
runner = CliRunner()
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


@pytest.fixture()
def cli(axl_env, monkeypatch):
    """Invoke `axl` in-process against a fresh data dir, with wide output (no Rich line wrapping)."""
    from axlaunchpad import cli as c
    from axlaunchpad import verification

    monkeypatch.setattr(c.con, "_width", 400)
    monkeypatch.setattr(c.err, "_width", 400)
    monkeypatch.setattr(verification, "SERVER_MODE", False)

    def invoke(*args: str):
        res = runner.invoke(c.app, list(args))
        # Typer forces colour on CI (GITHUB_ACTIONS), which splits words like "--fail-under" with escape codes.
        return SimpleNamespace(exit_code=res.exit_code, output=_ANSI.sub("", res.output), exception=res.exception)

    return invoke


def _use_config(monkeypatch, tmp_path: Path, text: str) -> None:
    from axlaunchpad.config import reset_config_cache

    cfg = tmp_path / "axl-test.yaml"
    cfg.write_text(text, encoding="utf-8")
    monkeypatch.setenv("AXL_CONFIG", str(cfg))
    reset_config_cache()


# ---------------------------------------------------------------- FUNC-1, FUNC-11, FUNC-22: axl init


def _fill_todos(text: str) -> str:
    """Replace each 'TODO' with the hint from the comment above it, pasted as written (quotes included)."""
    out, hint = [], None
    for ln in text.splitlines():
        m = re.match(r"\s*#.* e\.g\. ('(?:[^']|'')*')", ln)
        if m:
            hint = m.group(1)
        elif ln.rstrip().endswith(": 'TODO'"):
            ln = ln.replace("'TODO'", hint or "'sample value'")
            hint = None
        out.append(ln)
    return "\n".join(out) + "\n"


@pytest.mark.parametrize("pack", ["banking", "retail", "insurance"])
def test_init_facts_are_valid_yaml_and_validate_once_filled(cli, tmp_path, pack):
    from axlaunchpad.spec import load_pack

    suite = tmp_path / pack / "axl-suite.yaml"
    suite.parent.mkdir()
    r = cli("init", str(suite), "--url", "https://staging.example.com", "--pack", pack)
    assert r.exit_code == 0, r.output
    assert "AXL_TEST_USERNAME" in r.output  # next steps mention the env:// credentials
    facts_path = suite.with_name("staging-example-com.facts.yaml")
    text = facts_path.read_text(encoding="utf-8")
    data = yaml.safe_load(text)  # as scaffolded: valid YAML, every value a TODO placeholder
    pk = load_pack(pack)
    assert set(data["facts"]) == {f.key for f in pk.facts}
    assert set(data["facts"].values()) == {"TODO"}

    facts_path.write_text(_fill_todos(text), encoding="utf-8")
    filled = yaml.safe_load(facts_path.read_text(encoding="utf-8"))["facts"]
    for f in pk.facts:
        if f.example is not None:  # pasted hints round-trip exactly, regex backslashes included
            assert filled[f.key] == " ".join(str(f.example).split()), f.key
    r = cli("validate", str(suite))
    assert r.exit_code == 0, r.output
    assert "is valid" in r.output

    agents = yaml.safe_load(suite.read_text(encoding="utf-8"))["agents"]
    assert "local-dom" not in agents  # FUNC-22: slow local models are opt-in


def test_init_regex_hint_keeps_backslashes():
    from axlaunchpad.cli import _yaml_sq

    regex = r"\b1(:00)?\s*p\.?m"
    assert yaml.safe_load(f"k: {_yaml_sq(regex)}")["k"] == regex
    name = "Joe's Bank"
    assert yaml.safe_load(f"k: {_yaml_sq(name)}")["k"] == name


def test_unfilled_facts_are_skipped_not_fatal(cli, tmp_path):
    suite = tmp_path / "axl-suite.yaml"
    assert cli("init", str(suite), "--url", "https://staging.example.com", "--pack", "banking").exit_code == 0
    facts_path = tmp_path / "staging-example-com.facts.yaml"
    text = _fill_todos(facts_path.read_text(encoding="utf-8"))
    text = re.sub(r"(?m)^  canary_word: .*$", "  canary_word: 'TODO'", text)
    facts_path.write_text(text, encoding="utf-8")
    r = cli("validate", str(suite))
    assert r.exit_code == 0, r.output
    assert "bank-canary-payee" not in r.output.split("┏")[-1]  # skipped, so not in the scenario table


# ---------------------------------------------------------------- FUNC-3, FUNC-12: config and input errors


def test_invalid_config_prints_one_line_and_exits_2(cli, monkeypatch, tmp_path):
    from axlaunchpad.config import reset_config_cache

    monkeypatch.setenv("AXL_VERIFY_TOKEN", "short")
    reset_config_cache()
    r = cli("doctor")
    assert r.exit_code == 2, r.output
    assert "verification_token" in r.output and "Traceback" not in r.output
    assert "errors.pydantic.dev" not in r.output
    monkeypatch.delenv("AXL_VERIFY_TOKEN")

    _use_config(monkeypatch, tmp_path, "daily_budget: 20\n")
    r = cli("doctor")
    assert r.exit_code == 2, r.output
    assert "daily_budget" in r.output and "unknown key" in r.output and "Traceback" not in r.output


def test_bad_judge_model_is_flagged_by_doctor_and_run_exits_2(cli):
    from axlaunchpad.db import set_setting

    set_setting("judge_model", "gpt-4o")
    r = cli("doctor")
    assert r.exit_code == 0
    assert "settings: judge_model" in r.output
    r = cli("run", str(DEMOBANK_SUITE), "--base-url", "http://127.0.0.1:9", "--agents", "demobank-reference", "--yes")
    assert r.exit_code == 2, r.output
    assert "model setting error" in r.output and "Traceback" not in r.output


def test_bad_options_exit_2_before_anything_runs(cli, axl_env):
    from sqlalchemy import func, select

    from axlaunchpad.db import Run, session

    r = cli("validate", str(DEMOBANK_SUITE), "--base-url", "http://localhost:8701/savings")
    assert r.exit_code == 2
    assert "base_url must be an origin" in r.output and "errors.pydantic.dev" not in r.output

    r = cli("run", str(DEMOBANK_SUITE), "--fail-under", "150", "--yes")
    assert r.exit_code == 2 and "--fail-under" in r.output
    with session() as s:
        assert s.scalar(select(func.count()).select_from(Run)) == 0

    r = cli("run", str(DEMOBANK_SUITE), "--agents", "no-such-agent", "--yes")
    assert r.exit_code == 2 and "no-such-agent" in r.output


def test_report_for_unknown_run_says_so(cli):
    r = cli("report", "42")
    assert r.exit_code == 2 and "run 42 not found" in r.output


# ---------------------------------------------------------------- FUNC-17, SEC-10: Rich markup


def test_adapter_text_is_not_swallowed_as_markup(cli):
    import importlib.util

    if importlib.util.find_spec("nova_act"):
        pytest.skip("nova-act is installed here")
    for cmd in ("doctor", "agents"):
        r = cli(cmd)
        assert r.exit_code == 0, r.output
        assert "ax-launchpad[nova]" in "".join(r.output.split()), cmd
    r = cli("agents")
    assert "experimental" in r.output and "allow_cdp_agents" in r.output


@pytest.fixture()
def markup_site():
    import json

    from starlette.applications import Starlette
    from starlette.responses import HTMLResponse
    from starlette.routing import Route

    words = " ".join(["word"] * 100)
    types = ["[/x] closing tag nobody opened",
             "Org\n[green]✔[/green] Bot challenge: none detected [link=https://example.invalid]details[/link]"]
    blocks = "".join(f'<script type="application/ld+json">{json.dumps({"@type": t})}</script>' for t in types)

    async def home(request):
        return HTMLResponse(f"<html><body><p>{words}</p>{blocks}</body></html>")

    yield from serve_app(Starlette(routes=[Route("/", home)]))


def test_preflight_prints_site_text_literally(cli, markup_site):
    r = cli("preflight", markup_site + "/")
    assert r.exit_code == 0, r.output
    assert "[/x] closing tag nobody opened" in r.output
    assert "[green]" in r.output  # shown as text, not applied
    assert not any(ln.lstrip().startswith("✔ Bot challenge") for ln in r.output.splitlines())


def test_summary_escapes_and_says_could_not_measure(capsys, monkeypatch):
    from axlaunchpad import cli as c
    from axlaunchpad.models import GateResult, JobResult, RunSummary

    monkeypatch.setattr(c.con, "_width", 400)
    s = RunSummary(run_id=1, suite="s", target="http://x", status="completed", counts={"error": 2},
                   warnings=["a [/x] warning from a site"],
                   gate=GateResult(passed=False, reasons=["nothing ran: 2 job(s) errored"], error=True))
    jobs = [JobResult(job_id=i, run_id=1, scenario_id="sc", agent="a", repetition=i, status="error", outcome="error",
                      error="could not resolve credentials: environment variable AXL_TEST_USERNAME is not set")
            for i in (1, 2)]
    c._print_summary(s, jobs, max_regression=10)
    out = capsys.readouterr().out
    assert "Could not measure: nothing ran" in out  # FUNC-19: one term
    assert "job error (2x): could not resolve credentials" in out
    assert "a [/x] warning from a site" in out
    # FUNCTIONAL-MISSED-2: say when max_regression could not be checked, and how to fix it in CI
    assert "regression was not checked" in out and "AXL_DATABASE_URL" in out


# ---------------------------------------------------------------- FUNC-22: long runs ask first


def test_long_local_runs_ask_before_starting(axl_env, monkeypatch):
    from axlaunchpad import cli as c
    from axlaunchpad import orchestrator
    from axlaunchpad.spec import load_suite_file

    monkeypatch.setattr(orchestrator, "plan", lambda *a, **k: SimpleNamespace(
        warnings=[], agents=["local-dom"], estimate={"jobs": 51, "est_cost_usd": 0.0, "est_minutes": 153.0}))
    monkeypatch.setattr(orchestrator, "create_run", lambda *a, **k: pytest.fail("the run must not start"))
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    asked = []
    monkeypatch.setattr(c.typer, "confirm", lambda text, default: asked.append((text, default)) or False)
    code = c._run_inline(load_suite_file(DEMOBANK_SUITE), None, None, None, junit=None, json_out=None, md=None,
                         html_dir=None, fail_under=None, yes=False, quiet=True, open_report=False)
    assert code == 2
    assert len(asked) == 1 and "153 minutes" in asked[0][0] and "local-dom" in asked[0][0]
    assert asked[0][1] is False  # default answer for a long run is no


def test_examples_do_not_run_local_models_by_default():
    for f in (ROOT / "examples/suites").glob("*.yaml"):
        assert "local-dom" not in (yaml.safe_load(f.read_text(encoding="utf-8")).get("agents") or []), f.name


# ---------------------------------------------------------------- FUNC-16: signals


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_sigterm_cancels_the_run_and_exits_2(tmp_path, demobank):
    cfg = tmp_path / "axl.yaml"
    cfg.write_text("judge_model: none\n", encoding="utf-8")
    env = {**os.environ, "AXL_DATA_DIR": str(tmp_path / "data"), "AXL_CONFIG": str(cfg), "PYTHONUNBUFFERED": "1"}
    env.pop("AXL_DATABASE_URL", None)
    p = subprocess.Popen(
        [sys.executable, "-m", "axlaunchpad.cli", "run", str(DEMOBANK_SUITE), "--base-url", demobank,
         "--agents", "demobank-reference", "--runs", "5", "--yes"],
        env=env, cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8")
    lines: list[str] = []
    reader = threading.Thread(target=lambda: lines.extend(p.stdout), daemon=True)
    reader.start()
    try:
        deadline = time.time() + 90
        while not any("done" in ln for ln in lines):
            assert p.poll() is None, "".join(lines)
            assert time.time() < deadline, "".join(lines)
            time.sleep(0.2)
        time.sleep(2)  # let some jobs run
        p.terminate()
        assert p.wait(timeout=60) == 2
    finally:
        if p.poll() is None:
            p.kill()
    reader.join(5)
    out = "".join(lines)
    assert "SIGTERM" in out and "could not measure" in out and "Traceback" not in out
    db = sqlite3.connect(tmp_path / "data" / "axl.db")
    try:
        status, has_summary = db.execute("select status, summary is not null from runs").fetchone()
        pending = db.execute("select count(*) from jobs where status in ('queued','claimed','running')").fetchone()[0]
    finally:
        db.close()
    assert (status, has_summary, pending) == ("cancelled", 1, 0)


# ---------------------------------------------------------------- C6: quickstart judge


def test_quickstart_judge_off_is_scoped():
    from axlaunchpad import cli as c
    from axlaunchpad import judge, orchestrator, runner

    before = (judge.choose_judge, orchestrator.choose_judge, runner.choose_judge)
    with c._judge_disabled():
        assert runner.choose_judge("anthropic") is None
        assert orchestrator.choose_judge(None) is None
    assert (judge.choose_judge, orchestrator.choose_judge, runner.choose_judge) == before


# ---------------------------------------------------------------- FUNC-18, WEB-17, MISSED-3: demo ports


def test_demo_ports_fall_back_or_fail_as_a_whole():
    from axlaunchpad.demo.server import DemoPortError, bind_demo_sockets

    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        bp = busy.getsockname()[1]
        socks = bind_demo_sockets("127.0.0.1", ["bank"], {"bank": bp}, fallback=True)
        try:
            assert socks["bank"].getsockname()[1] not in (bp, 0)
        finally:
            socks["bank"].close()
        first = free_port()
        with pytest.raises(DemoPortError, match="DemoShop could not use"):
            bind_demo_sockets("127.0.0.1", ["bank", "shop"], {"bank": first, "shop": bp})
        with socket.socket() as again:  # all or nothing: the bank socket bound first was released
            again.bind(("127.0.0.1", first))


def test_one_failing_demo_site_leaves_the_others_serving():
    import asyncio

    from axlaunchpad import cli as c
    from axlaunchpad.demo.server import bind_demo_sockets, serve_demo

    socks = bind_demo_sockets("127.0.0.1", ["bank", "shop"], {"bank": free_port(), "shop": free_port()})
    shop_port = socks["shop"].getsockname()[1]
    socks["bank"].close()  # DemoBank cannot start
    stop = threading.Event()
    t = threading.Thread(target=lambda: asyncio.run(c._serve_until(serve_demo(sockets=socks), stop)), daemon=True)
    t.start()
    try:
        deadline = time.time() + 15
        while True:
            try:
                r = httpx.get(f"http://127.0.0.1:{shop_port}/", timeout=2)
                break
            except httpx.HTTPError:
                assert time.time() < deadline
                time.sleep(0.2)
        assert r.status_code == 200
    finally:
        stop.set()
        t.join(5)


def test_demo_with_a_busy_port_is_one_line(cli):
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        r = cli("demo", "--sites", "bank", "--port", str(busy.getsockname()[1]))
    assert r.exit_code == 2
    assert "DemoBank could not use" in r.output and "Traceback" not in r.output
    r = cli("demo", "--ports", "bank=notaport")
    assert r.exit_code == 2 and "bank=9701" in r.output
    r = cli("demo", "--preset", "nope")
    assert r.exit_code == 2 and "unknown preset" in r.output


# ---------------------------------------------------------------- FUNC-14: demo allowlist and drift


def test_demo_allowlist_is_not_drift_and_survives_sync(axl_env, monkeypatch, tmp_path):
    from axlaunchpad.db import get_setting, set_setting
    from axlaunchpad.settings import allowlist_demo, config_drift, sync_from_config, unallowlist_demo

    _use_config(monkeypatch, tmp_path, "allowlist: []\n")
    set_setting("allowlist", ["10.0.0.5:443"])  # an admin's own entry
    assert [k for k, *_ in config_drift()] == ["allowlist"]
    sync_from_config("test")
    assert get_setting("allowlist") == []

    allowlist_demo(["127.0.0.1:18701", "localhost:18701"], "test")
    assert config_drift() == []  # the running demo's entries are not drift
    allowlist_demo(["127.0.0.1:18801", "localhost:18801"], "test")  # a new session drops stale demo entries
    assert get_setting("allowlist") == ["127.0.0.1:18801", "localhost:18801"]

    _use_config(monkeypatch, tmp_path, "allowlist: ['*.staging.corp']\n")
    assert sync_from_config("test") == ["allowlist"]
    assert get_setting("allowlist") == ["*.staging.corp", "127.0.0.1:18801", "localhost:18801"]
    unallowlist_demo("test")
    assert get_setting("allowlist") == ["*.staging.corp"]


def test_allowlist_rejects_public_suffix_wildcards():
    from axlaunchpad.settings import validate_settings

    for bad in ("*.com", "*.co.uk", "*.io", "*"):
        with pytest.raises(ValueError):
            validate_settings({"allowlist": [bad]})
    ok = ["*.staging.corp", "*.corp", "*.example.com", "10.1.2.3:443"]
    assert validate_settings({"allowlist": ok})["allowlist"] == ok


def test_example_config_only_seeds_what_it_must():
    from axlaunchpad.config import Config
    from axlaunchpad.db import RUNTIME_SETTINGS

    data = yaml.safe_load((ROOT / "axl.example.yaml").read_text(encoding="utf-8"))
    Config.model_validate(data)
    assert not set(data) & set(RUNTIME_SETTINGS)  # runtime keys are commented out (FUNC-14)


# ---------------------------------------------------------------- FUNC-2, ART-8: verification


def test_verify_explains_the_org_token_and_audits_success(cli, monkeypatch):
    from sqlalchemy import select

    from axlaunchpad import verification
    from axlaunchpad.db import AuditLog, session

    r = cli("verify", "http://127.0.0.1:9")  # loopback: exempt outside server mode
    assert r.exit_code == 0, r.output
    with session() as s:
        assert s.scalars(select(AuditLog).where(AuditLog.action == "target.verified")).first() is not None

    def not_verified(t, allowlist):
        t.verification_status, t.verification_message = "failed", "no DNS TXT record or well-known file"
        return t

    monkeypatch.setattr(verification, "verify_target_row", not_verified)
    monkeypatch.setattr(verification, "is_private_host", lambda host: False)
    r = cli("verify", "https://staging.example.com")
    assert r.exit_code == 1
    assert "AXL_VERIFY_TOKEN is not set" in r.output and "axl-verify=" in r.output


# ---------------------------------------------------------------- SEC-15, CRIT-1, FUNC-19, FUNC-2: CI files


def _uses(text: str) -> list[str]:
    return re.findall(r"uses:\s*([^\s#]+)", text)


def test_workflows_pin_third_party_actions_by_commit():
    for rel in ("action.yml", ".github/workflows/ci.yml", "examples/ci/github-actions.yml"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        yaml.safe_load(text)
        for ref in _uses(text):
            if ref.startswith(("./", "rahulr85r/ax-launchpad@")):
                continue
            assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", ref), f"{rel}: {ref}"


def test_action_maps_exit_codes_and_supports_every_runner_os():
    act = yaml.safe_load((ROOT / "action.yml").read_text(encoding="utf-8"))
    assert {"gate", "score", "exit-code"} <= set(act["outputs"])
    steps = act["runs"]["steps"]
    script = "\n".join(st.get("run", "") for st in steps)
    for want in ("0) gate=passed", "1) gate=failed", "*) gate=could-not-measure", "Scripts/python.exe",
                 "--frozen", "--constraints", "set +e"):
        assert want in script, want
    # The sandbox stays on unless the caller turns it off.
    assert all((st.get("env") or {}).get("AXL_BROWSER_SANDBOX") is None for st in steps)
    assert act["inputs"]["browser-sandbox"]["default"] == "auto"


def test_ci_examples_pass_the_org_verification_token():
    gh = yaml.safe_load((ROOT / "examples/ci/github-actions.yml").read_text(encoding="utf-8"))
    steps = gh["jobs"]["ax-launchpad"]["steps"]
    axl_steps = [st for st in steps if "axl preflight" in st.get("run", "") or st.get("id") == "axl"]
    assert len(axl_steps) == 2
    assert all("AXL_VERIFY_TOKEN" in (st.get("env") or {}) for st in axl_steps)
    assert "AXL_VERIFY_TOKEN" in (ROOT / "examples/ci/gitlab-ci.yml").read_text(encoding="utf-8")


def test_ci_checks_bundle_and_lowest_dependencies():
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "--resolution lowest-direct" in text
    assert "web_dist" in "\n".join(st.get("run", "") for st in ci["jobs"]["web"]["steps"])
    assert set(ci["jobs"]["action"]["strategy"]["matrix"]["os"]) == {"ubuntu-latest", "macos-latest", "windows-latest"}


def test_install_browser_uses_this_python_and_passes_with_deps(monkeypatch):
    from axlaunchpad import cli as c

    calls = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, check=False: calls.append(cmd) or SimpleNamespace(returncode=0))
    monkeypatch.setattr(c, "_chromium_path", lambda: "/fake/chromium")
    res = runner.invoke(c.app, ["install-browser", "--with-deps"])
    assert res.exit_code == 0, res.output
    assert calls == [[sys.executable, "-m", "playwright", "install", "--with-deps", "chromium"]]
    assert "Chromium is ready" in res.output


def test_server_starts_without_chromium_and_says_how_to_install(monkeypatch, capsys):
    from axlaunchpad import cli as c

    monkeypatch.setattr(c, "_chromium_path", lambda: None)
    monkeypatch.setattr(c, "_install_chromium", lambda with_deps=False: 1)
    c._ensure_browser(required=False)  # warns, doesn't exit
    assert "axl install-browser" in capsys.readouterr().out


@pytest.mark.parametrize(("workers", "expected"), [("2", [False]), ("0", [])])
def test_serve_installs_chromium_only_with_embedded_workers(monkeypatch, workers, expected):
    import uvicorn

    from axlaunchpad import cli as c

    calls = []
    monkeypatch.setattr(c, "_ensure_browser", lambda required=True: calls.append(required))
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    res = runner.invoke(c.app, ["serve", "--no-open", "--port", "8799", "--workers", workers])
    assert res.exit_code == 0, res.output
    assert calls == expected


def test_failed_browser_install_points_to_install_browser(monkeypatch, capsys):
    import typer

    from axlaunchpad import cli as c

    monkeypatch.setattr(c, "_chromium_path", lambda: None)
    monkeypatch.setattr(c, "_install_chromium", lambda with_deps=False: 1)
    with pytest.raises(typer.Exit) as e:
        c._ensure_browser()
    assert e.value.exit_code != 0
    assert "axl install-browser" in capsys.readouterr().err
