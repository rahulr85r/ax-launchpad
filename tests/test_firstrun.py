# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""First run without a terminal: a one-time setup code becomes the first admin's sign-in (firstrun.py)."""

from __future__ import annotations

import stat
import sys
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(axl_env):
    from axlaunchpad import firstrun
    from axlaunchpad.api.app import app

    firstrun._failures.clear()
    yield TestClient(app, headers={"X-AXL-Client": "ui"})  # as the web UI sends it
    firstrun._failures.clear()


def test_a_fresh_server_waits_for_setup_and_the_code_works_once(client):
    from axlaunchpad.db import get_setting
    from axlaunchpad.firstrun import code_file, issue_code

    assert client.get("/api/setup").json() == {"needs_setup": True}
    code = issue_code()
    f = code_file()
    assert f.read_text().startswith(code + "\n")
    if sys.platform != "win32":
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
    assert code not in str(get_setting("_setup_code"))  # only its hash is stored

    assert client.post("/api/setup/claim", json={"code": "x" * 24, "name": "Priya"}).status_code == 403
    r = client.post("/api/setup/claim", json={"code": code, "name": "  Priya Shah  "})
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    assert client.get("/api/me", headers={"Authorization": f"Bearer {token}"}).json() == {"name": "Priya Shah",
                                                                                         "role": "admin"}
    assert not f.exists()
    assert client.get("/api/setup").json() == {"needs_setup": False}
    again = client.post("/api/setup/claim", json={"code": code, "name": "Mallory"})
    assert again.status_code == 403 and "already used" in again.json()["detail"]
    audit = client.get("/api/audit", headers={"Authorization": f"Bearer {token}"}).json()
    assert [a["action"] for a in audit] == ["setup.claim"] and audit[0]["actor"] == "Priya Shah"
    assert code not in str(audit) and token not in str(audit)


def test_a_new_code_replaces_the_old_one_and_codes_expire(client):
    from axlaunchpad.db import get_setting, set_setting
    from axlaunchpad.firstrun import issue_code

    old = issue_code()
    new = issue_code()
    assert client.post("/api/setup/claim", json={"code": old, "name": "a"}).status_code == 403
    v = get_setting("_setup_code")
    set_setting("_setup_code", {**v, "expires": (datetime.now(UTC) - timedelta(minutes=1)).isoformat()})
    r = client.post("/api/setup/claim", json={"code": new, "name": "a"})
    assert r.status_code == 403 and "expired" in r.json()["detail"]
    assert client.get("/api/setup").json() == {"needs_setup": True}


def test_no_code_once_the_server_has_an_admin(client):
    from axlaunchpad.db import create_token
    from axlaunchpad.firstrun import SetupError, issue_code, needs_setup

    code = issue_code()  # issued, then an admin was made another way (`axl token create`)
    create_token("ops", "admin")
    assert not needs_setup()
    r = client.post("/api/setup/claim", json={"code": code, "name": "late"})
    assert r.status_code == 409
    with pytest.raises(SetupError) as e:
        issue_code()
    assert e.value.code == 409


def test_a_runner_token_made_first_does_not_finish_setup(client):
    from axlaunchpad.db import create_token
    from axlaunchpad.firstrun import needs_setup

    create_token("ci", "runner")
    assert needs_setup()


def test_wrong_codes_are_rate_limited(client):
    from axlaunchpad.firstrun import MAX_FAILURES, issue_code

    code = issue_code()
    for _ in range(MAX_FAILURES):
        assert client.post("/api/setup/claim", json={"code": "wrong-code-123", "name": "x"}).status_code == 403
    assert client.post("/api/setup/claim", json={"code": code, "name": "x"}).status_code == 429


def test_serve_prints_a_setup_link_not_an_admin_token(axl_env, capsys):
    from axlaunchpad import cli
    from axlaunchpad.db import count_tokens
    from axlaunchpad.firstrun import code_file

    url = cli._first_run_link("0.0.0.0", 8700)  # what docker compose passes
    code = code_file().read_text().split()[0]
    assert url == f"http://127.0.0.1:8700/#/setup?code={code}"
    assert count_tokens() == 0
    out = capsys.readouterr().out
    assert "Finish setting up in your browser" in out and "axl setup-link" in out
    assert cli._base_url("::1", 8700) == "http://[::1]:8700"
    from axlaunchpad.db import create_token

    create_token("a", "admin")
    assert cli._first_run_link("127.0.0.1", 8700) is None


def test_setup_link_command(axl_env):
    from typer.testing import CliRunner

    from axlaunchpad.cli import app
    from axlaunchpad.db import create_token
    from axlaunchpad.firstrun import code_file

    r = CliRunner().invoke(app, ["setup-link", "--port", "8794"])
    assert r.exit_code == 0, r.output
    assert r.output.strip().endswith("/#/setup?code=" + code_file().read_text().split()[0])
    create_token("a", "admin")
    r = CliRunner().invoke(app, ["setup-link"])
    assert r.exit_code != 0 and "already has an admin" in r.output


@pytest.mark.parametrize(("env", "tty", "platform", "expected"), [
    ({}, True, "darwin", True),
    ({}, False, "darwin", False),            # output piped or a service manager
    ({"CI": "true"}, True, "darwin", False),
    ({"SSH_CONNECTION": "1 2 3 4"}, True, "linux", False),
    ({}, True, "linux", False),              # no display: a text browser could take over the terminal
    ({"DISPLAY": ":0"}, True, "linux", True),
    ({"AXL_NO_BROWSER": "1"}, True, "win32", False),
])
def test_the_browser_opens_only_from_a_desktop_terminal(monkeypatch, env, tty, platform, expected):
    from axlaunchpad import cli

    for k in ("CI", "SSH_CONNECTION", "AXL_NO_BROWSER", "DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(k, raising=False)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(cli.sys.stdout, "isatty", lambda: tty, raising=False)
    monkeypatch.setattr(cli.sys, "platform", platform)
    assert cli._should_open_browser(None) is expected
    assert cli._should_open_browser(True) is True and cli._should_open_browser(False) is False


def test_setup_status_needs_no_token_but_reveals_nothing_else(client):
    r = client.get("/api/setup")
    assert r.status_code == 200 and r.json() == {"needs_setup": True}
    assert client.get("/api/connections").status_code == 401  # everything else still needs a sign-in


def test_claiming_without_the_apps_header_is_refused(client, axl_env):
    """A form on another site can't send X-AXL-Client, so it can't reach the claim at all."""
    from fastapi.testclient import TestClient

    from axlaunchpad.api.app import app
    from axlaunchpad.firstrun import issue_code

    code = issue_code()
    bare = TestClient(app)
    assert bare.post("/api/setup/claim", json={"code": code, "name": "x"}).status_code == 401
    assert bare.post("/api/targets", json={}).status_code == 401  # other POSTs still need a token
    assert client.post("/api/targets", json={}).status_code == 401
