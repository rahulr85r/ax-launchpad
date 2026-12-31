# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Agent registry: maps catalog names (from axl.yaml) to adapter instances."""

from __future__ import annotations

import importlib
import re
from importlib.metadata import entry_points
from typing import Any

from ..config import get_config
from .base import AgentAdapter
from .browser_use import BrowserUseAgent
from .claude_browser import ClaudeBrowserUse
from .claude_cu import ClaudeComputerUse
from .dom_agent import DomAgent
from .fetcher import Fetcher
from .gemini_cu import GeminiComputerUse
from .nova import NovaActAgent
from .openai_cu import OpenAIComputerUse
from .scripted import ScriptedAgent

ADAPTERS: dict[str, type] = {
    "claude_cu": ClaudeComputerUse,
    "claude_browser": ClaudeBrowserUse,
    "openai_cu": OpenAIComputerUse,
    "gemini_cu": GeminiComputerUse,
    "nova_act": NovaActAgent,
    "browser_use": BrowserUseAgent,
    "dom": DomAgent,
    "fetcher": Fetcher,
    "scripted": ScriptedAgent,
}


class UnknownAgent(ValueError):
    pass


ENTRY_POINT_GROUP = "axlaunchpad.adapters"
_ADAPTER_REF = re.compile(r"^[A-Za-z_][\w.]*:[A-Za-z_]\w*$")


def installed_adapters() -> dict[str, Any]:
    """Adapters contributed by installed packages, e.g. in their pyproject.toml:
    [project.entry-points."axlaunchpad.adapters"]
    my_agent = "my_pkg.agent:MyAgent"
    """
    out: dict[str, Any] = {}
    for ep in entry_points(group=ENTRY_POINT_GROUP):
        if ep.name not in ADAPTERS:
            out[ep.name] = ep
    return out


def _adapter_class(name: str, adapter: Any, trusted: bool) -> type:
    if adapter in ADAPTERS:
        return ADAPTERS[adapter]
    plugins = installed_adapters()
    if adapter in plugins:
        return plugins[adapter].load()
    # "package.module:Class" loads code, so only the admin's axl.yaml may use it, never a suite.
    if trusted and isinstance(adapter, str) and _ADAPTER_REF.match(adapter):
        module, _, cls = adapter.partition(":")
        try:
            return getattr(importlib.import_module(module), cls)
        except (ImportError, AttributeError) as e:
            raise UnknownAgent(f"agent {name!r}: cannot load adapter {adapter!r}: {e}") from None
    known = ", ".join([*ADAPTERS, *plugins])
    raise UnknownAgent(f"agent {name!r} has unknown adapter {adapter!r}; known: {known} "
                       "(or 'package.module:Class' in axl.yaml)")


def build_agent(name: str, overrides: dict[str, Any] | None = None) -> AgentAdapter:
    catalog = get_config().agent_catalog()
    trusted = True
    if overrides and name in overrides:
        cfg, trusted = overrides[name], False
    elif name in catalog:
        cfg = catalog[name]
    else:
        raise UnknownAgent(f"unknown agent {name!r}; known: {', '.join(sorted(catalog))}")
    return _adapter_class(name, cfg.get("adapter"), trusted)(name, cfg)


def is_baseline(name: str) -> bool:
    """Non-AI agents (scripted reference journeys, or adapters that declare `baseline: true`)."""
    cfg = get_config().agent_catalog().get(name) or {}
    return cfg.get("adapter") == "scripted" or bool(cfg.get("baseline"))


def agent_model_ref(agent: AgentAdapter) -> str | None:
    ref = getattr(agent, "model_ref", None)
    if ref:
        return ref
    model = getattr(agent, "model", None)
    provider = getattr(agent, "provider", "none")
    if model and provider not in ("none", None):
        return f"{provider}:{model}"
    return None


def catalog_view() -> list[dict[str, Any]]:
    out = []
    for name, cfg in get_config().agent_catalog().items():
        try:
            agent = build_agent(name)
            ok, why = agent.available()
        except Exception as e:  # noqa: BLE001
            agent, ok, why = None, False, str(e)
        out.append({
            "name": name,
            "adapter": cfg.get("adapter"),
            "model": (getattr(agent, "model_ref", None) or cfg.get("model")) if agent else cfg.get("model"),
            "available": ok,
            "reason": why,
            "local": bool(getattr(agent, "local", False)) if agent else False,
            "fidelity": "simulated",
            "description": cfg.get("description", ""),
            "experimental": bool(cfg.get("experimental")),
        })
    return out
