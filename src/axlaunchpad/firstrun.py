# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""First run: the server has no admin yet, so whoever started it finishes setup in the browser.

`axl serve` issues a one-time setup code (and opens the browser at the setup page when it can). The code
works once, expires after a day, and only while the server has no active admin; claiming it creates the
first admin's sign-in. It is printed in the server's output and saved, readable only by the server's account,
as ``setup-code.txt`` in the data folder (for containers, where nobody watches the output). Only its hash is
kept in the database. `axl setup-link` issues a new one, for instance when it expired.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import os
import secrets as pysecrets
import threading
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path

SETTING = "_setup_code"
FILE = "setup-code.txt"
TTL = timedelta(hours=24)
# Failed claims allowed per window, per process: the code has 144 bits, so this only keeps a scanner quiet.
MAX_FAILURES, WINDOW_S = 20, 600

_failures: deque[float] = deque()
_lock = threading.Lock()


class SetupError(ValueError):
    def __init__(self, message: str, code: int = 400) -> None:
        super().__init__(message)
        self.code = code


def _hash(code: str) -> str:
    return hashlib.sha256(code.strip().encode()).hexdigest()


def code_file() -> Path:
    from .config import get_config

    return get_config().data_path / FILE


def needs_setup() -> bool:
    """True while no active admin sign-in exists."""
    from sqlalchemy import func, select

    from .db import ApiToken, session

    with session() as s:
        n = s.scalar(select(func.count()).select_from(ApiToken).where(ApiToken.role == "admin",
                                                                      ApiToken.revoked.is_(False)))
    return not n


def issue_code() -> str:
    """A fresh setup code (any earlier one stops working)."""
    from .db import set_setting

    if not needs_setup():
        raise SetupError("this server already has an admin: sign in, or create a sign-in with "
                         "`axl token create NAME --role admin`", 409)
    code = pysecrets.token_urlsafe(18)
    expires = datetime.now(UTC) + TTL
    set_setting(SETTING, {"hash": _hash(code), "expires": expires.isoformat()})
    f = code_file()
    f.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        f.unlink()
    fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        out.write(f"{code}\n# One-time AX Launchpad setup code; expires {expires:%Y-%m-%d %H:%M} UTC.\n")
    return code


def setup_path(code: str) -> str:
    return f"/#/setup?code={code}"


def _too_many_failures() -> bool:
    now = time.monotonic()
    with _lock:
        while _failures and now - _failures[0] > WINDOW_S:
            _failures.popleft()
        return len(_failures) >= MAX_FAILURES


def _failed() -> None:
    with _lock:
        _failures.append(time.monotonic())


def claim(code: str, name: str) -> tuple[int, str]:
    """Trade the setup code for the first admin's sign-in token: (token id, token). Works once."""
    from sqlalchemy.orm.exc import StaleDataError

    from .db import audit

    name = (name or "").strip()[:100]
    if not name:
        raise SetupError("enter a name for your sign-in, such as your own name")
    if _too_many_failures():
        raise SetupError("too many wrong setup codes: wait ten minutes and try again", 429)
    token = "axl_" + pysecrets.token_urlsafe(32)
    try:
        tid = _claim_in_db(code, name, token)
    except StaleDataError:  # another claim with the same code committed first
        raise SetupError("that setup code is wrong or was already used", 403) from None
    with contextlib.suppress(OSError):
        code_file().unlink()
    audit(name, "setup.claim", "token", tid, role="admin")
    return tid, token


def _claim_in_db(code: str, name: str, token: str) -> int:
    from sqlalchemy import func, select

    from .db import ApiToken, Setting, hash_token, session

    with session() as s:
        row = s.get(Setting, SETTING)
        value = row.value if row is not None and isinstance(row.value, dict) else {}
        try:
            expired = datetime.fromisoformat(str(value.get("expires"))) <= datetime.now(UTC)
        except ValueError:
            expired = True
        if row is None or not hmac.compare_digest(str(value.get("hash", "")), _hash(code or "")):
            _failed()
            raise SetupError("that setup code is wrong or was already used", 403)
        if expired:
            raise SetupError("that setup code has expired: restart the server, or run `axl setup-link`, "
                             "for a new one", 403)
        admins = s.scalar(select(func.count()).select_from(ApiToken).where(ApiToken.role == "admin",
                                                                           ApiToken.revoked.is_(False)))
        s.delete(row)  # a second claim racing this one fails here: the row is gone when it commits
        if admins:
            raise SetupError("this server already has an admin: ask them for a sign-in link", 409)
        t = ApiToken(name=name, token_hash=hash_token(token), role="admin")
        s.add(t)
        s.flush()
        return t.id
