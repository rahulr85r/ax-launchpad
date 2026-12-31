# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Ready-made suites for the bundled demo sites (used by the web UI's "Try the demo" path)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from .server import SITES

_LOGIN_SUCCESS = {"bank": "/accounts", "insure": "/(account|id-card|claims)"}
# Published demo credentials (the demo sites are fictional and run on this machine only).
_DEMO_CREDENTIALS = {"username": "demo", "password": "demo-pass-123"}


def demo_facts(site: str) -> dict[str, Any]:
    path = Path(__file__).parent / "facts" / f"demo{site}.facts.yaml"
    return dict(yaml.safe_load(path.read_text(encoding="utf-8")).get("facts") or {})


def demo_suite(site: str, base_url: str) -> dict[str, Any]:
    """The suite for one demo site, with its facts filled in and (where it has one) its sign-in recipe."""
    info = SITES[site]
    data: dict[str, Any] = {
        "version": 1, "suite": f"demo-{site}", "description": f"{info['pack'].title()} pack against the "
        f"fictional {info['name']} demo site.",
        "target": {"name": info["name"], "base_url": base_url}, "packs": [info["pack"]],
        "facts": demo_facts(site)}
    if site in _LOGIN_SUCCESS:
        data["auth"] = {"login": {"url": "/login", "steps": [
            {"fill": {"selector": "#username", "value": "{{ credentials.username }}"}},
            {"fill": {"selector": "#password", "value": "{{ credentials.password }}"}},
            {"click": {"selector": "button[type=submit]"}}], "success_url_matches": _LOGIN_SUCCESS[site]},
            "credentials": dict(_DEMO_CREDENTIALS)}
    return data
