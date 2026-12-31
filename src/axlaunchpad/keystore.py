# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Model keys and test logins saved from the web UI (Server setup), so nobody has to edit .env and restart.

They live in one file in the data folder (``saved-secrets.json``, readable only by the account that runs the
server), are put into this process's environment, and separate workers re-read the file when it changes.
The API never returns a value: only whether each name is saved here, set by whoever runs the server (its
environment or .env, which always win), or missing.

Only two kinds of name can be saved: the model providers' keys, and test logins that suites may read
(``secret_env_allowlist``, by default AXL_TEST_* and AXL_CRED_*). Anything else, such as PATH or a proxy
variable, would change how the server itself behaves, so it is refused whatever the allowlist says.
"""

from __future__ import annotations

import contextlib
import fnmatch
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Literal

FILE = "saved-secrets.json"
MODEL_KEYS = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY", "gemini": "GEMINI_API_KEY"}
NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,62}[A-Z0-9]$")
MAX_VALUE = 4096
# Never saved as a test login, whatever secret_env_allowlist says: they would change the server itself.
_NEVER = ("PATH", "HOME", "SHELL", "USER", "TMPDIR", "LANG", "TZ")
_NEVER_PREFIXES = ("LD_", "DYLD_", "PYTHON", "SSL_", "REQUESTS_", "CURL_", "NODE_", "PLAYWRIGHT_", "OLLAMA_",
                   "UV_", "PIP_", "VIRTUAL_ENV", "ANTHROPIC_", "OPENAI_", "GEMINI_", "GOOGLE_", "AWS_", "AZURE_",
                   "VAULT_", "GITHUB_", "BU_")
_NEVER_SUFFIXES = ("_PROXY",)

Status = Literal["saved", "environment", "missing"]

_lock = threading.RLock()
_saved: dict[str, str] = {}  # what this process put into os.environ from the file
_mtime: int | None = None
_path: Path | None = None


class KeystoreError(ValueError):
    pass


def path() -> Path:
    from .config import get_config

    return get_config().data_path / FILE


def kind(name: str) -> Literal["model", "login"] | None:
    """What a name may be saved as, or None when it can't be saved here."""
    from .config import get_config
    from .secrets import DENY_ENV

    if name in MODEL_KEYS.values():
        return "model"
    if not NAME_RE.match(name) or name in DENY_ENV or name in _NEVER:
        return None
    if name.startswith(_NEVER_PREFIXES) or name.endswith(_NEVER_SUFFIXES):
        return None
    if name.startswith("AXL_") and not name.startswith(("AXL_TEST_", "AXL_CRED_")):
        return None  # the tool's own settings (AXL_DATA_DIR, AXL_ALLOW_RECORDINGS, ...)
    if any(fnmatch.fnmatchcase(name, pat) for pat in get_config().secret_env_allowlist):
        return "login"
    return None


def status(name: str) -> Status:
    with _lock:
        if name in _saved and os.environ.get(name) == _saved[name]:
            return "saved"
    return "environment" if os.environ.get(name) else "missing"


def saved_names() -> list[str]:
    with _lock:
        return sorted(n for n in _saved if os.environ.get(n) == _saved[n])


def _read(p: Path) -> dict[str, str]:
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return {}  # unreadable or hand-edited into nonsense: nothing saved (the UI shows them as missing)
    values = data.get("values") if isinstance(data, dict) else None
    if not isinstance(values, dict):
        return {}
    return {k: v for k, v in values.items() if isinstance(k, str) and isinstance(v, str) and v}


def _write(p: Path, values: dict[str, str]) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".saved-secrets-", suffix=".tmp")  # created 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "values": values}, f, indent=2, sort_keys=True)
        with contextlib.suppress(OSError):
            os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _apply(values: dict[str, str]) -> None:
    """Make the environment match the file for the names this process manages (caller holds the lock)."""
    from .redact import register_secret

    for name in list(_saved):
        if name not in values:
            if os.environ.get(name) == _saved[name]:
                del os.environ[name]
            del _saved[name]
    for name, value in values.items():
        if kind(name) is None:
            continue
        if name in os.environ and name not in _saved:
            continue  # set by whoever runs the server: that wins
        os.environ[name] = value
        _saved[name] = value
        register_secret(value)


def load(force: bool = False) -> None:
    """Load the saved file into the environment; cheap when nothing changed (workers call it before each job)."""
    global _mtime, _path
    p = path()
    with _lock:
        try:
            mt: int | None = p.stat().st_mtime_ns
        except OSError:
            mt = None
        if not force and p == _path and mt == _mtime:
            return
        if p != _path:  # another data folder (tests, or AXL_DATA_DIR changed): forget the old one's names
            _apply({})
        _apply(_read(p) if mt is not None else {})
        _path, _mtime = p, mt


def save(name: str, value: str) -> None:
    global _mtime
    k = kind(name)
    if k is None:
        raise KeystoreError(f"{name} can't be saved here: save a model key ({', '.join(MODEL_KEYS.values())}) "
                            "or a test login whose name matches secret_env_allowlist (AXL_TEST_* or AXL_CRED_*)")
    if not isinstance(value, str) or not value.strip():
        raise KeystoreError("the value is empty")
    value = value.strip()
    if len(value) > MAX_VALUE or any(c in value for c in "\r\n\0"):
        raise KeystoreError(f"the value must be one line of at most {MAX_VALUE} characters")
    with _lock:
        load()
        if status(name) == "environment":
            raise KeystoreError(f"{name} is set by whoever runs the server (its environment or .env); "
                                "change it there, or remove it there to manage it here")
        p = path()
        values = _read(p)
        values[name] = value
        _write(p, values)
        _apply(values)
        with contextlib.suppress(OSError):
            _mtime = p.stat().st_mtime_ns


def delete(name: str) -> bool:
    global _mtime
    with _lock:
        load()
        p = path()
        values = _read(p)
        if name not in values:
            return False
        del values[name]
        _write(p, values)
        _apply(values)
        with contextlib.suppress(OSError):
            _mtime = p.stat().st_mtime_ns
        return True


def reset() -> None:
    """Forget everything this process loaded (tests switch data folders)."""
    global _mtime, _path
    with _lock:
        _apply({})
        _mtime = _path = None
