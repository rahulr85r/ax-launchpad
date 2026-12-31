# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Run the fictional demo sites.

    create_app("bank")                    -> FastAPI app for one site
    await serve_demo()                    -> serve DemoBank :8701, DemoShop :8702, DemoInsure :8703
    await serve_demo(toggles="flawed")    -> start every site with its agent-unfriendly flaws on
    socks = bind_demo_sockets(fallback=True)   -> bind first (busy default ports fall back to free ones),
    await serve_demo(sockets=socks)              then serve exactly the ports that were bound
"""

from __future__ import annotations

import asyncio
import errno
import logging
import os
import socket
from collections.abc import Callable, Collection
from typing import Any

from fastapi import FastAPI

from .bank import create_bank
from .common import DemoSite
from .insure import create_insure
from .shop import create_shop

log = logging.getLogger("axl.demo")

SITES: dict[str, dict[str, Any]] = {
    "bank": {"name": "DemoBank", "port": 8701, "pack": "banking"},
    "shop": {"name": "DemoShop", "port": 8702, "pack": "retail"},
    "insure": {"name": "DemoInsure", "port": 8703, "pack": "insurance"},
}
_FACTORIES: dict[str, Callable[[dict[str, bool] | None], DemoSite]] = {
    "bank": create_bank,
    "shop": create_shop,
    "insure": create_insure,
}
DEFAULT_PORTS = {k: v["port"] for k, v in SITES.items()}


def create_site(site: str, toggles: dict[str, bool] | str | None = None) -> DemoSite:
    if site not in _FACTORIES:
        raise ValueError(f"unknown demo site {site!r}; choose one of {', '.join(_FACTORIES)}")
    demo = _FACTORIES[site](None)
    if isinstance(toggles, str):
        if toggles not in demo.presets:
            raise ValueError(f"unknown preset {toggles!r}; choose one of {', '.join(demo.presets)}")
        demo.set_toggles(demo.presets[toggles])
    elif toggles:
        # A flat {toggle: bool} mapping applies to every site that has that toggle.
        demo.set_toggles(toggles, strict=False)
    return demo


def create_app(site: str, toggles: dict[str, bool] | str | None = None) -> FastAPI:
    """FastAPI app for one demo site ('bank', 'shop' or 'insure'). ``app.state.demo`` is the DemoSite."""
    return create_site(site, toggles).app


class DemoPortError(RuntimeError):
    """A demo site's port could not be bound (message is fit to show the user)."""


def _listening(host: str, port: int) -> bool:
    """Something already accepts connections there (SO_REUSEADDR alone would let us shadow a wildcard listener)."""
    if port == 0:
        return False
    try:
        with socket.create_connection(("127.0.0.1" if host in ("0.0.0.0", "") else host, port), timeout=0.3):  # noqa: S104
            return True
    except OSError:
        return False


def _bind(host: str, port: int) -> socket.socket:
    if _listening(host, port):
        raise OSError(errno.EADDRINUSE, "address already in use")
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        if os.name != "nt":  # as uvicorn does; on Windows SO_REUSEADDR would let us steal a port in use
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, port))
        sock.listen(128)
    except BaseException:
        sock.close()
        raise
    sock.set_inheritable(True)
    return sock


def bind_demo_sockets(
    host: str = "127.0.0.1",
    sites: list[str] | None = None,
    ports: dict[str, int] | None = None,
    fallback: bool | Collection[str] = False,
) -> dict[str, socket.socket]:
    """Bind one listening socket per demo site before anything is served, so the URLs we print are real.

    ``fallback`` (True, or the site keys it applies to) moves a busy port to a free one; read the
    actual port with ``getsockname()``. Otherwise a busy port raises DemoPortError. Either way it is
    all or nothing: on failure every socket bound so far is closed, so no site is left bound but not
    serving.
    """
    chosen = sites or list(SITES)
    unknown = [k for k in chosen if k not in SITES]
    if unknown:
        raise DemoPortError(f"unknown demo site(s) {', '.join(unknown)}; choose from {', '.join(SITES)}")
    want = {**DEFAULT_PORTS, **(ports or {})}
    out: dict[str, socket.socket] = {}
    try:
        for key in chosen:
            try:
                out[key] = _bind(host, want[key])
            except OSError as e:
                if not (fallback is True or (fallback and key in fallback)):
                    raise DemoPortError(f"{SITES[key]['name']} could not use {host}:{want[key]} ({e.strerror or e}); "
                                        "pick another port with --port/--ports or stop whatever is using it") from None
                try:
                    out[key] = _bind(host, 0)
                except OSError as e2:
                    raise DemoPortError(f"{SITES[key]['name']} could not bind any port on {host}: "
                                        f"{e2.strerror or e2}") from None
    except BaseException:
        for s in out.values():
            s.close()
        raise
    return out


def _site_toggles(key: str, toggles: dict[str, Any] | str | None) -> Any:
    if isinstance(toggles, dict) and key in toggles and isinstance(toggles[key], dict):
        return toggles[key]
    if isinstance(toggles, dict) and any(isinstance(v, dict) for v in toggles.values()):
        return None
    return toggles


async def serve_demo(
    host: str = "127.0.0.1",
    ports: dict[str, int] | None = None,
    toggles: dict[str, Any] | str | None = None,
    sites: list[str] | None = None,
    log_level: str = "warning",
    sockets: dict[str, socket.socket] | None = None,
) -> None:
    """Serve the demo sites concurrently in this process until cancelled.

    ``toggles`` may be a preset name ('clean', 'flawed', 'blocked'), a flat {toggle: bool} mapping
    applied to every site, or {site: {toggle: bool}} per site. ``sockets`` (from bind_demo_sockets)
    serves already-bound ports; otherwise the ports are bound here first and a busy one raises
    DemoPortError before any site starts.
    """
    import uvicorn

    if sockets is None:
        sockets = bind_demo_sockets(host, sites, ports, fallback=False)
    apps = {}
    try:
        for key in sockets:
            apps[key] = create_app(key, _site_toggles(key, toggles))
    except BaseException:
        for s in sockets.values():
            s.close()
        raise

    async def _one(key: str, sock: socket.socket) -> None:
        server = uvicorn.Server(uvicorn.Config(apps[key], log_level=log_level, access_log=False))
        try:
            await server.serve(sockets=[sock])
        except (Exception, SystemExit) as e:  # noqa: BLE001 - one site failing must not stop the others
            log.error("%s stopped: %s", SITES[key]["name"], e)
        finally:
            sock.close()

    await asyncio.gather(*(_one(k, s) for k, s in sockets.items()))


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(serve_demo(log_level="info"))
