# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Secret references: ``env://VAR``, ``file://path``, ``vault://mount/path#key`` or a literal.

Resolved values are registered with the redactor so they never appear in evidence,
logs or anything sent to a judge model.
"""

from __future__ import annotations

import fnmatch
import os
import re
from pathlib import Path

import httpx

from .redact import register_secret


class SecretError(ValueError):
    pass


# Never readable from a suite, whatever the allowlist says: the tool's own keys and config.
DENY_ENV = {
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY",
    "VAULT_TOKEN", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AZURE_CLIENT_SECRET",
    "AXL_DATABASE_URL", "AXL_CONFIG", "AXL_DATA_DIR",
}


def secrets_dir() -> Path:
    from .config import get_config

    cfg = get_config()
    d = Path(cfg.secrets_dir).expanduser() if cfg.secrets_dir else cfg.data_path / "secrets"
    d.mkdir(parents=True, exist_ok=True)
    return d.resolve()


def safe_secret_path(raw: str) -> Path:
    """Suites may only read files inside the admin's secrets directory."""
    base = secrets_dir()
    p = Path(raw).expanduser()
    p = (p if p.is_absolute() else base / p).resolve()
    if not p.is_relative_to(base):
        raise SecretError(f"secret files must live under {base} (set secrets_dir in axl.yaml)")
    if not p.is_file():
        raise SecretError(f"secret file not found: {p.name}")
    return p


def _env_allowed(name: str) -> bool:
    from .config import get_config

    if name in DENY_ENV:
        return False
    return any(fnmatch.fnmatchcase(name, pat) for pat in get_config().secret_env_allowlist)


def resolve(ref: str) -> str:
    if not isinstance(ref, str):
        raise SecretError("secret reference must be a string")
    if ref.startswith("env://"):
        from . import keystore

        keystore.load()  # test logins an admin saved in Server setup
        name = ref[6:]
        if not _env_allowed(name):
            raise SecretError(f"env://{name} is not allowed; suites may read only variables matching "
                              "secret_env_allowlist in axl.yaml (default AXL_TEST_*, AXL_CRED_*)")
        if name not in os.environ:
            raise SecretError(f"environment variable {name} is not set")
        value = os.environ[name]
    elif ref.startswith("file://"):
        value = safe_secret_path(ref[7:]).read_text(encoding="utf-8").strip()
    elif ref.startswith("vault://"):
        value = _hashicorp_vault(ref[8:])
    else:
        value = ref  # literal (fine for demo sites; use env/file/vault for anything real)
    register_secret(value)
    return value


def resolve_all(refs: dict[str, str]) -> dict[str, str]:
    return {k: resolve(v) for k, v in refs.items()}


def _hashicorp_vault(path: str) -> str:
    """HashiCorp Vault KV v2: vault://<mount>/<path>#<key> using VAULT_ADDR and VAULT_TOKEN."""
    addr = os.environ.get("VAULT_ADDR")
    token = os.environ.get("VAULT_TOKEN")
    if not addr or not token:
        raise SecretError("vault:// references need VAULT_ADDR and VAULT_TOKEN")
    from .config import get_config

    if "#" not in path or "/" not in path:
        raise SecretError("vault reference must look like vault://<mount>/<path>#<key>")
    location, key = path.split("#", 1)
    if not re.fullmatch(r"[A-Za-z0-9_\-]+(/[A-Za-z0-9_.\-]+)+", location) or ".." in location.split("/"):
        raise SecretError("invalid vault path")
    allowed = get_config().vault_allowed_prefixes
    if not any(location == a.rstrip("/") or location.startswith(a.rstrip("/") + "/") for a in allowed):
        raise SecretError(f"vault path {location} is not under vault_allowed_prefixes in axl.yaml")
    mount, _, sub = location.partition("/")
    url = f"{addr.rstrip('/')}/v1/{mount}/data/{sub}"
    try:
        r = httpx.get(url, headers={"X-Vault-Token": token}, timeout=10)
        r.raise_for_status()
        data = r.json()["data"]["data"]
    except Exception as e:  # noqa: BLE001
        raise SecretError(f"could not read vault secret {location}: {type(e).__name__}") from None
    if key not in data:
        raise SecretError(f"vault secret {location} has no key {key}")
    return str(data[key])
