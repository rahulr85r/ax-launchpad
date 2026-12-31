# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import socket
import threading
import time

import pytest


@pytest.fixture()
def axl_env(tmp_path, monkeypatch):
    """Fresh data dir + database for each test."""
    from axlaunchpad.config import reset_config_cache
    from axlaunchpad.db import get_engine, reset_engine
    from axlaunchpad.redact import clear_registered_secrets
    from axlaunchpad.verification import set_server_mode

    # `axl serve` and `axl worker` switch on server mode for the whole process; a test that ran them
    # must not change how later tests treat loopback targets.
    set_server_mode(False)
    monkeypatch.setenv("AXL_DATA_DIR", str(tmp_path / "axl"))
    monkeypatch.delenv("AXL_DATABASE_URL", raising=False)
    monkeypatch.delenv("AXL_CONFIG", raising=False)
    reset_config_cache()
    reset_engine()
    clear_registered_secrets()
    get_engine()
    yield tmp_path
    from axlaunchpad import keystore

    keystore.reset()  # keys a test saved from the UI leave the environment with its data folder
    set_server_mode(False)
    reset_engine()
    reset_config_cache()
    clear_registered_secrets()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def serve_app(app):
    """Serve an ASGI app over real HTTP on a free port; yields the base URL."""
    import uvicorn

    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        t.join(timeout=5)


@pytest.fixture()
def demobank():
    """DemoBank served over real HTTP (Playwright needs a socket) on a free port."""
    from axlaunchpad.demo import create_app

    yield from serve_app(create_app("bank"))
