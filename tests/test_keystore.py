# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Model keys and test logins saved from Server setup (keystore.py): never shown back, safe names only."""

from __future__ import annotations

import json
import os
import stat
import sys

import pytest
from fastapi.testclient import TestClient

FAKE_OPENAI = "sk-test-not-a-real-key-0123456789"
FAKE_PASSWORD = "correct-horse-battery-staple"


@pytest.fixture()
def api(axl_env, monkeypatch):
    from axlaunchpad.api.app import app
    from axlaunchpad.db import create_token

    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    for k in [k for k in os.environ if k.startswith(("AXL_TEST_", "AXL_CRED_"))]:
        monkeypatch.delenv(k)
    c = TestClient(app)
    c.tokens = {r: create_token(f"t-{r}", r)[1] for r in ("viewer", "runner", "editor", "admin")}  # type: ignore[attr-defined]
    return c


def h(api, role="admin"):
    return {"Authorization": f"Bearer {api.tokens[role]}"}


def test_a_saved_key_connects_the_provider_and_is_never_shown_again(api):
    from axlaunchpad import keystore
    from axlaunchpad.gateway import provider_available

    assert provider_available("openai")[0] is False
    r = api.put("/api/connections/OPENAI_API_KEY", json={"value": f"  {FAKE_OPENAI}  "}, headers=h(api))
    assert r.status_code == 200, r.text
    row = next(m for m in r.json()["models"] if m["provider"] == "openai")
    assert row["status"] == "saved" and row["available"] is True
    assert os.environ["OPENAI_API_KEY"] == FAKE_OPENAI and provider_available("openai")[0]
    agents = api.get("/api/agents", headers=h(api, "viewer")).json()
    assert next(a for a in agents if a["name"] == "openai")["available"] is True

    f = keystore.path()
    assert json.loads(f.read_text())["values"] == {"OPENAI_API_KEY": FAKE_OPENAI}
    if sys.platform != "win32":
        assert stat.S_IMODE(f.stat().st_mode) == 0o600
    for path in ("/api/connections", "/api/audit", "/api/settings", "/api/agents"):
        assert FAKE_OPENAI not in api.get(path, headers=h(api)).text, path
    audit = api.get("/api/audit", headers=h(api)).json()
    assert audit[0]["action"] == "secret.save" and audit[0]["object_id"] == "OPENAI_API_KEY"

    from axlaunchpad.redact import redact

    assert FAKE_OPENAI not in redact(f"key={FAKE_OPENAI}")  # never in evidence or judge prompts

    r = api.delete("/api/connections/OPENAI_API_KEY", headers=h(api))
    assert next(m for m in r.json()["models"] if m["provider"] == "openai")["status"] == "missing"
    assert "OPENAI_API_KEY" not in os.environ and not provider_available("openai")[0]
    assert api.delete("/api/connections/OPENAI_API_KEY", headers=h(api)).status_code == 404


def test_values_set_on_the_server_win_and_cant_be_changed_here(api, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "from-the-environment")
    rows = api.get("/api/connections", headers=h(api)).json()
    assert next(m for m in rows["models"] if m["provider"] == "gemini")["status"] == "environment"
    r = api.put("/api/connections/GEMINI_API_KEY", json={"value": "other"}, headers=h(api))
    assert r.status_code == 422 and "set by whoever runs the server" in r.json()["detail"]
    assert os.environ["GEMINI_API_KEY"] == "from-the-environment"
    assert api.delete("/api/connections/GEMINI_API_KEY", headers=h(api)).status_code == 404


@pytest.mark.parametrize("name", ["PATH", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "PYTHONPATH", "HTTPS_PROXY",
                                  "AXL_DATA_DIR", "AXL_ALLOW_RECORDINGS", "ANTHROPIC_AUTH_TOKEN", "VAULT_TOKEN",
                                  "AWS_SECRET_ACCESS_KEY", "SOME_RANDOM_NAME", "axl_test_lower", "AXL_TEST_"])
def test_only_model_keys_and_allowlisted_test_logins_can_be_saved(api, name):
    r = api.put(f"/api/connections/{name}", json={"value": "x" * 12}, headers=h(api))
    assert r.status_code in (404, 422), (name, r.text)
    assert os.environ.get(name) != "x" * 12


def test_a_wide_allowlist_still_cannot_reach_the_servers_own_settings(api, axl_env, monkeypatch):
    from axlaunchpad import keystore
    from axlaunchpad.config import reset_config_cache

    cfg = axl_env / "axl.yaml"
    cfg.write_text("secret_env_allowlist: ['*']\n")
    monkeypatch.setenv("AXL_CONFIG", str(cfg))
    reset_config_cache()
    assert keystore.kind("STAGING_PASSWORD") == "login"
    for name in ("PATH", "LD_PRELOAD", "NO_PROXY", "AXL_DATABASE_URL", "PLAYWRIGHT_BROWSERS_PATH", "OLLAMA_HOST"):
        assert keystore.kind(name) is None, name


def test_saved_test_logins_are_what_suites_read(api):
    from axlaunchpad.secrets import SecretError, resolve

    with pytest.raises(SecretError):
        resolve("env://AXL_TEST_PASSWORD")
    r = api.put("/api/connections/AXL_TEST_PASSWORD", json={"value": FAKE_PASSWORD}, headers=h(api))
    assert {"name": "AXL_TEST_PASSWORD", "status": "saved"} in r.json()["logins"]
    assert resolve("env://AXL_TEST_PASSWORD") == FAKE_PASSWORD
    assert FAKE_PASSWORD not in api.get("/api/connections", headers=h(api)).text
    # The guided setup's credential check sees it straight away.
    suite = ("suite: s\ntarget: {base_url: 'http://127.0.0.1:9'}\nagents: [fetcher]\n"
             "auth:\n  login:\n    url: /login\n    steps:\n"
             "      - fill: {selector: '#u', value: '{{ credentials.username }}'}\n"
             "      - fill: {selector: '#p', value: '{{ credentials.password }}'}\n"
             "      - click: {selector: button}\n"
             "  credentials: {username: env://AXL_TEST_USERNAME, password: env://AXL_TEST_PASSWORD}\n"
             "scenarios:\n  - {id: x, title: X, category: task, task: do it, auth: session}\n")
    v = api.post("/api/suites/validate", json={"yaml": suite}, headers=h(api, "editor")).json()
    assert v.get("credentials") == {"username": "missing", "password": "set"}, v


def test_one_line_values_only(api):
    for bad in ("two\nlines", "nul\0byte", "   "):
        r = api.put("/api/connections/AXL_TEST_USERNAME", json={"value": bad}, headers=h(api))
        assert r.status_code == 422, bad


def test_only_admins_see_or_change_connections(api):
    for role in ("viewer", "runner", "editor"):
        assert api.get("/api/connections", headers=h(api, role)).status_code == 403
        assert api.put("/api/connections/OPENAI_API_KEY", json={"value": "k" * 10}, headers=h(api, role)).status_code == 403
        assert api.delete("/api/connections/OPENAI_API_KEY", headers=h(api, role)).status_code == 403
        assert api.post("/api/connections/check", json={"provider": "openai"}, headers=h(api, role)).status_code == 403
    assert "OPENAI_API_KEY" not in os.environ


def test_separate_workers_pick_up_changes_from_the_file(api):
    """Another process (the API) saved a key: a worker's next load() sees it, and sees it removed."""
    from axlaunchpad import keystore

    keystore.load()
    f = keystore.path()
    f.write_text(json.dumps({"version": 1, "values": {"ANTHROPIC_API_KEY": "sk-ant-from-the-api-process"}}))
    os.utime(f, ns=(f.stat().st_atime_ns, f.stat().st_mtime_ns + 5_000_000))
    keystore.load()
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-ant-from-the-api-process"
    assert keystore.status("ANTHROPIC_API_KEY") == "saved"
    f.write_text(json.dumps({"version": 1, "values": {}}))
    os.utime(f, ns=(f.stat().st_atime_ns, f.stat().st_mtime_ns + 10_000_000))
    keystore.load()
    assert "ANTHROPIC_API_KEY" not in os.environ


def test_a_broken_file_means_nothing_saved_not_a_crash(api):
    from axlaunchpad import keystore

    keystore.path().write_text("{not json")
    keystore.load(force=True)
    assert api.get("/api/connections", headers=h(api)).status_code == 200


def test_the_key_check_reports_the_kind_of_answer_never_the_providers_text(api, monkeypatch):
    from axlaunchpad import gateway

    class Refused(Exception):
        status_code = 401

    class Down(Exception):
        pass

    Down.__name__ = "APIConnectionError"
    leak = f"Incorrect API key provided: {FAKE_OPENAI[:12]}...{FAKE_OPENAI[-4:]}"
    ok, msg = gateway._check_failure("OpenAI", Refused(leak))
    assert not ok and "refused this key (401)" in msg and FAKE_OPENAI[:12] not in msg
    ok, msg = gateway._check_failure("OpenAI", Down(leak))
    assert not ok and "Couldn't reach OpenAI" in msg and FAKE_OPENAI[:12] not in msg

    class Limited(Exception):
        status_code = 429

    assert gateway._check_failure("OpenAI", Limited())[0] is True

    r = api.post("/api/connections/check", json={"provider": "openai"}, headers=h(api)).json()
    assert r["ok"] is False and "No OpenAI key" in r["message"]  # nothing to check: no call is made

    calls = []

    class FakeModels:
        def list(self, **kw):
            calls.append(kw)
            raise Refused(leak)

    class FakeOpenAI:
        def __init__(self, **kw):
            self.models = FakeModels()

    import openai

    monkeypatch.setattr(openai, "OpenAI", FakeOpenAI)
    api.put("/api/connections/OPENAI_API_KEY", json={"value": FAKE_OPENAI}, headers=h(api))
    r = api.post("/api/connections/check", json={"provider": "openai"}, headers=h(api)).json()
    assert calls and r["ok"] is False and "refused this key" in r["message"] and FAKE_OPENAI[:12] not in str(r)
    assert api.post("/api/connections/check", json={"provider": "evil"}, headers=h(api)).status_code == 422
