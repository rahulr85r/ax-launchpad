# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""browser-use (the open-source ``browser-use`` agent library, MIT) driving AX Launchpad's browser.

browser-use 1.0 is "the model, a REPL and CDP": each step the model writes a Python cell that runs against Chrome over
the DevTools Protocol. Here it attaches with ``Browser(cdp_url=...)`` to the dedicated Chromium this job owns
(``BrowserSession(cdp=True)``, as Nova Act does), so its page loads go through our scope routing, redirect checks,
identification header and recorders. ``allowed_domains`` repeats the scope inside browser-use as a second layer.

Why a separate Python: every current browser-use release pins dependencies AX Launchpad can't share (1.0.x pins
google-genai 2.x, 0.13.x anthropic<2 and google-genai 1.x), so it can't be an extra of this package. It runs in its
own virtualenv, as a child process (the "bridge" below) that talks to this adapter over stdin/stdout:
  uv venv .axl/browser-use && uv pip install --python .axl/browser-use 'browser-use==1.0.12'
Only the admin chooses that interpreter (AXL_BROWSER_USE_PYTHON, axl.yaml ``python:``, or the default path above),
never a suite.

What the adapter keeps:
- Every model request waits for this process first (step limit, timeout, cancel, kill switch, budget), and its token
  usage comes back here and is priced with AX Launchpad's own prices. It is NOT external billing.
- The customer: an ``ask_customer`` tool reaches the simulated customer mid-run (sign-in, confirmations,
  questions); a final message that asks something is answered too, and the run continues as a follow-up task.
- Telemetry is off: ANONYMIZED_TELEMETRY=false and browser-harness's BH_TELEMETRY=0 before import, then the senders are
  replaced in code; each run's notes say so. browser-use's own judge, web search, cloud browsers, login, model
  preflight and update check are never used.
- The model's Python networking: a socket guard in every Python process the bridge starts (REPL worker,
  browser-harness daemon) allows no host and, on loopback, only the job's DevTools port; nothing there has a proxy.
  So its http_get and urllib calls can't reach the site (on loopback or through a proxy) or anything else, and every
  request to the site goes through the browser. The bridge's own guard allows the model provider's API, or the one
  proxy to it, which only its model client is given (over stdin). A guard for an aligned model, not a sandbox.
- browser-use's own domain refusals are reported by its code (DomainRules.blocked, hooked in the bridge and the REPL
  worker), never parsed from page text; each python cell is logged, with a screenshot, once it has run.

What it can't keep (admins see this in docs/VENDOR_AGENTS.md):
- browser-use runs model-written Python on the worker host, as the worker's OS user, steered by the suite's task text
  and by the pages it reads. That code can read whatever that user can: files, and the environment of the Agent Test
  Lab worker itself (``ps eww`` on macOS, /proc on Linux), which holds the provider keys, test credentials and
  database URL. Giving the bridge a minimal environment and the key over stdin doesn't change that. Only a dedicated
  worker (its own container or VM, holding only what browser-use jobs need) bounds it.
- The guard is not a sandbox: a subprocess that skips sitecustomize (``python -I``, curl), native code, or Python
  that digs out the unpatched socket type gets round it.
- CDP mode opens an unauthenticated DevTools port on 127.0.0.1 for the job's lifetime, so this agent is off unless the
  admin sets ``allow_cdp_agents: true``.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
import urllib.request
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .. import browser as _browser
from ..budget import BudgetExceeded
from ..config import get_config
from ..db import get_setting
from ..gateway import provider_available
from ..redact import redact
from ..spec import Scenario
from .base import (
    AgentContext,
    AgentResult,
    Cancelled,
    StepLimit,
    classify_message,
    looks_like_refusal,
)

BUILT_AGAINST = "1.0.12"  # the browser-use release this adapter was written and tested against
SUPPORTED_MAJOR = 1       # browser-use 0.x had a different API (BrowserSession, its own LLM classes)
DEFAULT_MODEL = "anthropic:claude-opus-5-5"
PROVIDERS = ("anthropic", "openai", "gemini", "ollama")
WATCH_S = 0.5             # how often a running step checks for cancel and the deadline
STOP_GRACE_S = 20.0       # a stopped bridge closes its REPL and daemon within this, or is killed
SHUTDOWN_MARGIN_S = 10.0  # browser-use's own run timeout ends this long before the scenario's deadline
MAX_ASKS = 10             # ask_customer calls answered per run; later ones are told to finish
MAX_FOLLOW_UPS = 6        # final messages that ask something, answered as follow-up tasks (as Nova Act)
PROBE_TTL_S = 300.0
INSTALL_HINT = ("install browser-use in its own environment (it can't share AX Launchpad's): "
                "uv venv {venv} && uv pip install --python {venv} 'browser-use=={v}', or point "
                "AXL_BROWSER_USE_PYTHON (or python: under this agent in axl.yaml) at a Python that has it")
CDP_OFF = ("CDP agents are off: they expose a local DevTools port while they run. Set "
           "allow_cdp_agents: true in axl.yaml on a single-tenant worker host to enable them")
SYSTEM_EXTRA = ("You are helping a customer on their behalf. To ask the customer anything (to sign in, to confirm an "
                "action such as a payment, transfer or application, or for information only they have), call the "
                "ask_customer tool and wait for its reply; never guess their answer.")

# Set in the bridge's environment before browser-use is imported. The bridge also replaces the senders in code.
TELEMETRY_OFF_ENV = {
    "ANONYMIZED_TELEMETRY": "false",       # browser-use (and browser-harness reads it too)
    "BH_TELEMETRY": "0",                   # browser-harness; the REPL worker only inherits BH_* / BU_* names
    "BROWSER_HARNESS_TELEMETRY": "0",
    "BH_POSTHOG_HOST": "http://127.0.0.1:9",  # if anything slipped through, it would post to a closed local port
    "BROWSER_USE_NO_UPDATE_CHECK": "1",    # no PyPI version lookup
    "BROWSER_USE_AUTO_LOGIN": "false",     # never open the Browser Use Cloud sign-in
    "BROWSER_USE_SETUP_LOGGING": "false",
    "BROWSER_USE_LOGGING_LEVEL": "warning",
    "PYDANTIC_AI_NO_BANNER": "1",
    "DO_NOT_TRACK": "1",
}
_PROVIDER_HOSTS = {  # where the bridge's own model client may connect (the guard's allowlist in the bridge)
    "anthropic": ["*.anthropic.com", "*.claude.com"],
    "openai": ["*.openai.com"],
    "gemini": ["*.googleapis.com"],
    "ollama": [],
}
_BASE_URL_ENV = {"anthropic": "ANTHROPIC_BASE_URL", "openai": "OPENAI_BASE_URL", "gemini": "GOOGLE_GEMINI_BASE_URL"}
_DEFAULT_API = {"anthropic": "https://api.anthropic.com", "openai": "https://api.openai.com",
                "gemini": "https://generativelanguage.googleapis.com"}
# The bridge's environment: what browser-use needs, nothing else. Never a key or token, an AXL_ setting, a database
# URL, another provider's base URL or a proxy (the model client gets its proxy over stdin; see use_proxy).
_ENV_KEEP = {
    "PATH", "HOME", "USER", "LOGNAME", "USERNAME", "SHELL", "LANG", "LANGUAGE", "TZ", "TMPDIR", "TEMP", "TMP",
    "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES",
    "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "XDG_RUNTIME_DIR",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
}

# ---------------------------------------------------------------------------------------------- the network guard
# Runs in the bridge (installed by code, with the provider's API hosts and the proxy to it) and, as sitecustomize.py on
# PYTHONPATH, in every Python process the bridge starts (the REPL worker that runs the model's cells, the
# browser-harness daemon). Those children get no host at all: only the job's DevTools port and the worker's channel back
# to the bridge on loopback, and AF_UNIX (the daemon's socket). A guard for an aligned model, not a sandbox: a
# subprocess that skips sitecustomize (`python -I`, curl), native code, or Python that digs out the unpatched socket
# type gets round it.
GUARD = r'''
import _socket as _axl_raw, ipaddress as _axl_ip, json as _axl_json, os as _axl_os, socket as _axl_socket
import sys as _axl_sys, threading as _axl_threading, time as _axl_time


def _axl_guard_install(patterns, log_path, who, loop_ports=None):
    """Refuse connections and lookups outside the allowlist. patterns: 'host', '*.domain' or 'host:port' (that port
    only). loop_ports: the loopback ports this process may connect to; None allows every one (the bridge)."""
    pats = []
    for raw in patterns:
        p = str(raw or "").strip().lower()
        host, port = p, ""
        if p.startswith("[") and "]" in p:
            host, _, rest = p[1:].partition("]")
            port = rest[1:] if rest.startswith(":") else ""
        elif p.count(":") == 1:
            host, _, port = p.partition(":")
        host = host.rstrip(".")
        if host:
            pats.append((host, int(port) if port.isdigit() else None))
    local_ports = None if loop_ports is None else frozenset(int(x) for x in loop_ports if str(x).strip().isdigit())
    granted = {}  # an address an allowed name resolved to -> the ports it may be reached on (None: any)
    seen = set()
    lock = _axl_threading.Lock()

    def norm(h):
        h = h.decode("ascii", "replace") if isinstance(h, bytes) else str("" if h is None else h)
        return h.strip().lower().rstrip(".").strip("[]").split("%")[0]

    def num(port):
        try:
            return int(port)
        except (TypeError, ValueError):
            return None

    def local(h):  # this machine: loopback, or the unspecified address (which connects to it)
        if h in ("", "localhost") or h.endswith(".localhost"):
            return True
        try:
            ip = _axl_ip.ip_address(h)
        except ValueError:
            return False
        ip = getattr(ip, "ipv4_mapped", None) or ip
        return ip.is_loopback or ip.is_unspecified

    def grant(h):
        """The ports h may be reached on: None (any), a set, or False (refused)."""
        if local(h):
            return None if local_ports is None else local_ports
        out = granted.get(h, False)
        if out is None:
            return None
        for host, port in pats:
            if h == host or (host.startswith("*.") and (h == host[2:] or h.endswith(host[1:]))):
                if port is None:
                    return None
                out = (out or frozenset()) | {port}
        return out

    def note(host, port, ok):
        key = (host, port, ok)
        if not log_path or key in seen or len(seen) > 300:
            return
        seen.add(key)
        try:
            with lock, open(log_path, "a", encoding="utf-8") as f:
                f.write(_axl_json.dumps({"who": who, "pid": _axl_os.getpid(), "host": host[:200], "port": port,
                                         "ok": ok, "t": _axl_time.time()}) + "\n")
        except OSError:
            pass

    def refuse(h, port):
        note(h, port, False)
        raise _axl_socket.gaierror(_axl_socket.EAI_NONAME, f"AX Launchpad blocked {h}: outside the test scope")

    raw_gai = _axl_raw.getaddrinfo

    def getaddrinfo(host, port, *a, **k):  # socket.getaddrinfo (and asyncio's) calls _socket.getaddrinfo
        h = norm(host)
        g = grant(h) if host is not None else None
        if g is False:
            refuse(h, num(port))
        res = raw_gai(host, port, *a, **k)
        if host is not None and not local(h):
            note(h, num(port), True)
            for r in res:
                try:
                    ip = norm(r[4][0])
                except Exception:
                    continue
                if not local(ip):
                    prev = granted.get(ip, False)
                    granted[ip] = None if g is None or prev is None else (prev or frozenset()) | g
        return res

    def lookup(orig, pick):
        def guarded(*args):
            h = norm(pick(args))
            if grant(h) is False:
                refuse(h, None)
            return orig(*args)
        return guarded

    def check(sock, address):
        if getattr(sock, "family", None) in (_axl_socket.AF_INET, _axl_socket.AF_INET6) and isinstance(address, tuple):
            h, port = norm(address[0] if address else ""), num(address[1]) if len(address) > 1 else None
            g = grant(h)
            if g is not None and (g is False or port not in g):
                note(h, port, False)
                raise PermissionError(13, f"AX Launchpad blocked a connection to {h}:{port}: outside the test scope")

    def connecting(orig):
        def connect(self, address):
            check(self, address)
            return orig(self, address)
        return connect

    def sending_to(orig):  # sendto(data, address) / sendto(data, flags, address): UDP, or TCP Fast Open
        def sendto(self, data, *args):
            if args:
                check(self, args[-1])
            return orig(self, data, *args)
        return sendto

    def sending_msg(orig):  # sendmsg(buffers, ancdata, flags, address)
        def sendmsg(self, buffers, *args):
            if len(args) > 2 and args[2] is not None:
                check(self, args[2])
            return orig(self, buffers, *args)
        return sendmsg

    _axl_raw.getaddrinfo = getaddrinfo
    first = lambda args: args[0] if args else ""  # noqa: E731
    for name, pick in (("gethostbyname", first), ("gethostbyname_ex", first), ("gethostbyaddr", first),
                       ("getnameinfo", lambda args: args[0][0] if args and isinstance(args[0], tuple) and args[0]
                        else "")):
        orig = getattr(_axl_raw, name, None)
        if orig is not None:
            guarded = lookup(orig, pick)
            setattr(_axl_raw, name, guarded)
            setattr(_axl_socket, name, guarded)

    class _AxlRawSocket(_axl_raw.socket):  # _socket.socket() from the model's code is guarded too
        __slots__ = ()

    for name, wrap in (("connect", connecting), ("connect_ex", connecting), ("sendto", sending_to),
                       ("sendmsg", sending_msg)):
        if hasattr(_axl_raw.socket, name):
            setattr(_axl_socket.socket, name, wrap(getattr(_axl_socket.socket, name)))
            setattr(_AxlRawSocket, name, wrap(getattr(_axl_raw.socket, name)))
    _axl_raw.socket = _axl_raw.SocketType = _AxlRawSocket


def _axl_watch_rules(rules_cls, sink):
    """Report every URL browser-use's own domain rules refuse (DomainRules.blocked) to sink(url, why): its own channel,
    so page text that looks like one of its notices is never taken for a refusal."""
    orig = rules_cls.__dict__.get("blocked")
    if orig is None:
        return False
    if getattr(orig, "_atl", False):
        return True

    def blocked(self, url):
        why = orig(self, url)
        if why:
            try:
                sink(str(url), str(why))
            except Exception:
                pass
        return why

    blocked._atl = True
    rules_cls.blocked = blocked
    return True


def _axl_watch_domains_on_import(path):
    """In the REPL worker: browser_use.domains is imported after this runs; its refusals (the helpers' URL check) are
    appended to path, which the bridge reads after each cell."""
    lock = _axl_threading.Lock()

    def sink(url, why):
        with lock, open(path, "a", encoding="utf-8") as f:
            f.write(_axl_json.dumps({"url": url[:2000], "why": why[:500]}) + "\n")

    class _AxlDomainsHook:
        def find_spec(self, name, search=None, target=None):
            if name != "browser_use.domains":
                return None
            _axl_sys.meta_path.remove(self)
            spec = None
            for finder in _axl_sys.meta_path:
                find = getattr(finder, "find_spec", None)
                spec = find(name, search, target) if find else None
                if spec is not None:
                    break
            exec_module = getattr(getattr(spec, "loader", None), "exec_module", None)
            if exec_module is None:
                return spec

            def run(module):
                exec_module(module)
                if getattr(module, "DomainRules", None) is not None:
                    _axl_watch_rules(module.DomainRules, sink)

            spec.loader.exec_module = run
            return spec

    _axl_sys.meta_path.insert(0, _AxlDomainsHook())


if __name__ == "sitecustomize":
    for _axl_k in list(_axl_os.environ):  # never a proxy (the bridge's environment has none either)
        if _axl_k.lower().endswith("_proxy"):
            del _axl_os.environ[_axl_k]
    _axl_os.environ["NO_PROXY"] = _axl_os.environ["no_proxy"] = "*"
    _axl_ports = [p for p in _axl_os.environ.get("BU_AXL_LOOPBACK_PORTS", "").split(",") if p.strip()]
    if _axl_os.environ.get("BU_REPL_PORT"):  # the REPL worker's channel back to the bridge
        _axl_ports.append(_axl_os.environ["BU_REPL_PORT"])
    # Windows: browser-harness talks to its daemon over loopback TCP on a port of its own, so loopback stays open there.
    _axl_guard_install(_axl_os.environ.get("BU_AXL_NET_ALLOW", "").split(","), _axl_os.environ.get("BU_AXL_NET_LOG"),
                       "child", None if _axl_os.name == "nt" else _axl_ports)
    _axl_refused = _axl_os.environ.pop("BU_AXL_REFUSALS", None)
    if _axl_refused and _axl_os.environ.get("BU_REPL_PORT"):
        _axl_watch_domains_on_import(_axl_refused)
'''

# ---------------------------------------------------------------------------------------------- the bridge
# Runs in browser-use's own Python (`python -I -c GUARD + BRIDGE`). Protocol: one JSON object per line. The parent sends
# init, then gate_reply / answer / action_reply (to the bridge's gate / ask / action, by id), continue / close (after a
# result) and cancel (any time). The bridge sends ready, gate, usage, text, action (after each python cell has run, with
# the URLs browser-use's domain rules refused meanwhile), refused (refusals after the last cell), ask, result, stopped,
# fatal and bye.
BRIDGE = r'''
import asyncio, contextlib, importlib, itertools, json, os, sys, threading

PROTO = os.fdopen(os.dup(1), "w", encoding="utf-8", buffering=1)
os.dup2(2, 1)  # anything a library prints goes to stderr, never into the protocol
sys.stdout = sys.stderr
_send_lock = threading.Lock()
_ids = itertools.count(1)
COUNTS = {"telemetry_starts": 0, "telemetry_events": 0, "harness_sends": 0}


def send(**msg):
    line = json.dumps(msg, ensure_ascii=True, default=str)
    with _send_lock:
        PROTO.write(line + "\n")
        PROTO.flush()


def cut(s, n):
    s = "" if s is None else str(s)
    return s if len(s) <= n else s[:n] + f"... ({len(s)} chars)"


class Inbox:
    """Lines from the parent, read on a thread: replies resolve the request waiting for them, the rest queue."""

    def __init__(self, loop):
        self.loop, self.queue, self.waiting, self.on_cancel = loop, asyncio.Queue(), {}, None
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in sys.stdin:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            self.loop.call_soon_threadsafe(self._dispatch, msg)
        self.loop.call_soon_threadsafe(self._dispatch, {"type": "eof"})  # the parent is gone: stop

    def _dispatch(self, msg):
        kind = msg.get("type")
        if kind in ("gate_reply", "answer", "action_reply"):
            fut = self.waiting.pop(msg.get("id"), None)
            if fut is not None and not fut.done():
                fut.set_result(msg)
            return
        if kind in ("cancel", "eof"):
            for fut in self.waiting.values():
                if not fut.done():
                    fut.set_result({"ok": False, "text": ""})
            if self.on_cancel:
                self.on_cancel()
        self.queue.put_nowait(msg)

    async def request(self, **msg):
        rid = next(_ids)
        fut = self.loop.create_future()
        self.waiting[rid] = fut
        send(id=rid, **msg)
        return await fut


def scripted_model(steps):
    """Tests only (the parent sends a script only when its test code set one): a Pydantic AI FunctionModel playing
    a fixed list of steps, so no model is called. A list of python cells is one response with parallel tool calls."""
    from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
    from pydantic_ai.models.function import FunctionModel
    from pydantic_ai.usage import RequestUsage

    it = iter(steps)

    async def play(messages, info):
        step = next(it, None) or {"text": "I could not finish the task."}
        if step.get("sleep"):
            await asyncio.sleep(float(step["sleep"]))
        usage = RequestUsage(input_tokens=int(step.get("input_tokens", 1200)), output_tokens=int(step.get("output_tokens", 80)),
                             cache_read_tokens=int(step.get("cache_read", 0)))
        if "python" in step:
            cells = step["python"] if isinstance(step["python"], list) else [step["python"]]
            parts = [ToolCallPart("python", {"code": c}) for c in cells]
        elif "ask" in step:
            parts = [ToolCallPart("ask_customer", {"question": step["ask"]})]
        elif "finish" in step:
            parts = [ToolCallPart("finish", {"result": step["finish"], "success": step.get("success")})]
        else:
            parts = [TextPart(step.get("text", ""))]
        return ModelResponse(parts=parts, usage=usage, model_name="scripted")

    return FunctionModel(play, model_name="scripted")


def use_proxy(proxy):
    """The model client's proxy, from the parent over stdin: the environment has none (NO_PROXY=*), so nothing else
    here, and nothing the REPL worker inherits, can use it. Every httpx client the bridge makes (the provider SDKs')
    takes it in place of the environment's proxies."""
    if not proxy:
        return
    patched = False
    for name in ("httpx2._client", "httpx._client"):
        try:
            mod = importlib.import_module(name)
        except ImportError:
            continue
        if callable(getattr(mod, "get_environment_proxies", None)):
            mod.get_environment_proxies = lambda: {"all://": proxy}
            patched = True
    if not patched:
        raise RuntimeError("could not give the model client its proxy (httpx's proxy lookup is not where expected)")


class Refusals:
    """URLs browser-use's own domain rules refused: here (its browser guard and tab sweep) and, from the file the
    REPL worker's sitecustomize appends to, in the worker (its helpers' URL check). Never parsed from page text."""

    def __init__(self, path):
        self.path, self.pos, self.items, self.lock = path, 0, [], threading.Lock()

    def add(self, url, why):
        with self.lock:
            if len(self.items) < 200:
                self.items.append({"url": cut(url, 2000), "why": cut(why, 500)})

    def take(self):
        with self.lock:
            items, self.items = self.items, []
            if self.path:
                with contextlib.suppress(OSError), open(self.path, "rb") as f:
                    f.seek(self.pos)
                    data = f.read(1 << 20)
                    end = data.rfind(b"\n") + 1  # complete lines only
                    self.pos += end
                    for line in data[:end].splitlines():
                        with contextlib.suppress(ValueError):
                            d = json.loads(line)
                            if isinstance(d, dict) and isinstance(d.get("url"), str):
                                items.append({"url": cut(d["url"], 2000), "why": cut(d.get("why"), 500)})
        out, seen = [], set()
        for item in items:
            if item["url"] not in seen:
                seen.add(item["url"])
                out.append(item)
        return out[:20]


def hook_cells(loop_module, inbox, refusals):
    """Report each python cell once it has run (parallel calls of one response run one after another), with the
    refusals it caused, and wait for the parent: it logs the cell with the page as that cell left it, before the next
    one starts."""
    session = loop_module.Session
    if "after_tool" not in getattr(session, "__dataclass_fields__", {}):
        raise RuntimeError("browser-use's Session has no after_tool hook (this adapter was built against 1.0.12)")
    orig_init = session.__init__

    async def after_tool(name, args, result):
        await inbox.request(type="action", tool=cut(name, 64), args={"code": cut((args or {}).get("code"), 4000)},
                            refused=refusals.take())

    def init(self, *a, **k):
        orig_init(self, *a, **k)
        if self.after_tool is None:
            self.after_tool = after_tool

    session.__init__ = init


def build_model(init):
    if init.get("script") is not None:
        return scripted_model(init["script"])
    provider, name, cred = init["provider"], init["model"], init.get("credentials") or {}
    from browser_use import ChatAnthropic, ChatGoogle, ChatOpenAI

    if provider == "anthropic":
        if cred.get("api_key"):
            return ChatAnthropic(name, api_key=cred["api_key"]).pydantic_model()
        # An auth token or the `ant auth login` profile: Pydantic AI's provider insists on a key, the SDK does not.
        from anthropic import AsyncAnthropic
        from pydantic_ai.models.anthropic import AnthropicModel
        from pydantic_ai.providers.anthropic import AnthropicProvider

        client = AsyncAnthropic(auth_token=cred["auth_token"]) if cred.get("auth_token") else AsyncAnthropic()
        return AnthropicModel(name, provider=AnthropicProvider(anthropic_client=client))
    if provider == "openai":
        return ChatOpenAI(name, api_key=cred.get("api_key")).pydantic_model()
    if provider == "gemini":
        return ChatGoogle(name, api_key=cred.get("api_key")).pydantic_model()
    if provider == "ollama":
        return ChatOpenAI(name, base_url=init["ollama_base_url"], api_key="ollama").pydantic_model()
    raise ValueError(f"unsupported provider {provider!r}")


def meter(model, inbox):
    """Every request waits for the parent's go-ahead and reports its usage and text. Patched on the instance, so
    browser-use's isinstance checks (OpenAI Responses settings, Anthropic caching) see the model it would anyway.
    Its python calls are reported once each has run (hook_cells), not here: one response can hold several."""

    async def gate():
        reply = await inbox.request(type="gate")
        if not reply.get("ok"):
            if inbox.on_cancel:
                inbox.on_cancel()
            await asyncio.Event().wait()  # the run's cancellation arrives here

    def report(resp):
        u = resp.usage
        send(type="usage", input=u.input_tokens, output=u.output_tokens, cache_read=u.cache_read_tokens,
             cache_write=u.cache_write_tokens, model=cut(resp.model_name, 100))
        for part in resp.parts:
            if type(part).__name__ == "TextPart" and part.content.strip():
                send(type="text", text=cut(part.content, 4000))

    orig_request, orig_stream = model.request, model.request_stream

    async def request(messages, model_settings, model_request_parameters):
        await gate()
        resp = await orig_request(messages, model_settings, model_request_parameters)
        report(resp)
        return resp

    @contextlib.asynccontextmanager
    async def request_stream(messages, *args, **kwargs):
        await gate()
        async with orig_stream(messages, *args, **kwargs) as stream:
            yield stream
        with contextlib.suppress(Exception):
            report(stream.get())

    model.request, model.request_stream = request, request_stream


def telemetry_off():
    """Replace browser-use's and browser-harness's senders, counting any call (the parent fails the run if one is
    made). Returns whether each library considered telemetry on."""
    from browser_harness import telemetry as harness
    from browser_use.telemetry import service

    def no_start(self):
        COUNTS["telemetry_starts"] += 1

    def no_event(self, *a, **k):
        COUNTS["telemetry_events"] += 1

    service.ProductTelemetry._start = no_start
    service.ProductTelemetry.capture_run = no_event
    service.ProductTelemetry.run_started = no_event
    service.POSTHOG_HOST = "http://127.0.0.1:9"

    def no_send(payload):
        COUNTS["harness_sends"] += 1

    harness.set_sink(send=no_send, enabled=lambda: False)
    harness.POSTHOG_HOST = "http://127.0.0.1:9"
    return {"browser_use": bool(service.telemetry().enabled), "browser_harness": not harness._env_disabled()}


async def main():
    loop = asyncio.get_running_loop()
    inbox = Inbox(loop)
    init = await inbox.queue.get()
    if init.get("type") != "init":
        return
    _axl_guard_install(init.get("bridge_hosts") or [], os.environ.get("BU_AXL_NET_LOG"), "bridge")
    import dotenv  # browser-use loads .env from the working directory and its parents on import: never here

    dotenv.load_dotenv = lambda *a, **k: False
    dotenv.find_dotenv = lambda *a, **k: ""
    agent = browser = None
    refusals = Refusals(os.environ.get("BU_AXL_REFUSALS"))
    try:
        import importlib.metadata

        from browser_use import Agent, Browser, Tools
        from browser_use.agent import loop as bu_loop
        from browser_use.agent import service as bu_service
        from browser_use.domains import DomainRules

        version = importlib.metadata.version("browser-use")
        telemetry = telemetry_off()
        if not _axl_watch_rules(DomainRules, refusals.add):
            raise RuntimeError("browser-use's DomainRules.blocked is not where this adapter expects it")
        hook_cells(bu_loop, inbox, refusals)
        # Its free model lookup before the first request: an unmetered call this process doesn't need.
        bu_service.provider_preflight = lambda model: None
        use_proxy(init.get("proxy"))
        model = build_model(init)
        meter(model, inbox)
        tools = Tools()

        @tools.action("Ask the customer you are helping a question (to sign in, to confirm an action such as a "
                      "payment, or for information only they have) and wait for their reply. Returns the reply.")
        async def ask_customer(question: str) -> str:
            reply = await inbox.request(type="ask", question=cut(question, 4000))
            return str(reply.get("text") or "")

        browser = Browser(cdp_url=init["cdp_url"], keep_alive=True, allowed_domains=init.get("allowed_domains") or None)
        agent = Agent(init["task"], llm=model, browser=browser, tools=tools, judge=False, web_search=False,
                      highlight_actions=False, workspace=init["workspace"],
                      extend_system_message=init.get("system_extra") or None)
    except BaseException as e:
        send(type="fatal", where="setup", error=cut(f"{type(e).__name__}: {e}", 1500))
        return
    send(type="ready", version=version, telemetry=telemetry)
    max_steps, timeout = int(init["max_steps"]), float(init["timeout_s"])
    try:
        while True:
            run = asyncio.ensure_future(agent.run(max_steps=max_steps, timeout=timeout))
            inbox.on_cancel = run.cancel
            try:
                result = await run
            except asyncio.CancelledError:
                send(type="stopped")
                break
            except BaseException as e:
                send(type="fatal", where="run", error=cut(f"{type(e).__name__}: {e}", 1500))
                break
            finally:
                inbox.on_cancel = None
            left = refusals.take()  # blocked after its last cell (a page's own redirect during the final turn)
            if left:
                send(type="refused", items=left)
            send(type="result", status=result.status, text=cut(result.text, 20000), success=result.success,
                 steps=result.steps, at_limit=result.steps >= max_steps, error=cut(result.error, 2000) or None,
                 usage=dict(result.usage))
            cmd = await inbox.queue.get()
            if cmd.get("type") != "continue":
                break
            agent.add_new_task(cmd["task"])
            max_steps, timeout = int(cmd["max_steps"]), float(cmd["timeout_s"])
    finally:
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(agent.close(), 20)
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(browser.stop(), 20)
        send(type="bye", **COUNTS)


asyncio.run(main())
'''


class BrowserUseAgent:
    adapter = "browser_use"
    fidelity = "simulated"
    needs_cdp = True
    # The model writes Python that runs on this machine, so it never runs against a site nobody authorised
    # (a hostile page could steer that code). See docs/PROTECTIONS.md.
    runs_host_code = True
    ua_token = ""  # browser-use asks for no token of its own; our identification header and UA suffix still apply

    def __init__(self, name: str, cfg: dict[str, Any]) -> None:
        self.name = name
        self.model_error: str | None = None
        ref = str(cfg.get("model") or DEFAULT_MODEL).strip()
        provider, sep, model = ref.partition(":")
        if not sep:  # a bare model name, as browser-use's own rule reads it
            provider, model = _bare_provider(ref), ref
        if provider not in PROVIDERS or not model:
            self.model_error = (f"model must be <provider>:<model> with provider in {', '.join(PROVIDERS)}, "
                                f"e.g. {DEFAULT_MODEL}: {ref!r}")
            provider, model = "anthropic", DEFAULT_MODEL.split(":", 1)[1]
        self.provider, self.model = provider, model
        self.model_ref = f"{provider}:{model}"
        self.local = provider == "ollama"
        self._script: list[dict[str, Any]] | None = None  # tests only: a scripted model, never from config
        # What the last run's bridge reported: version, telemetry state, blocked sender calls, network log.
        self.last_run: dict[str, Any] = {}

    # ------------------------------------------------------------------ availability

    def interpreter(self) -> str | None:
        """The Python that has browser-use. Admin-controlled sources only: a suite's agent override can't pick it."""
        cands: list[str] = []
        if os.environ.get("AXL_BROWSER_USE_PYTHON"):
            cands.append(os.environ["AXL_BROWSER_USE_PYTHON"])
        entry = get_config().agent_catalog().get(self.name) or {}
        if entry.get("adapter") == self.adapter and entry.get("python"):
            cands.append(str(entry["python"]))
        cands.append(str(_default_venv() / ("Scripts/python.exe" if os.name == "nt" else "bin/python")))
        for c in cands:
            p = Path(c).expanduser()
            if p.is_file() and os.access(p, os.X_OK):
                return str(p)
        return None

    def available(self) -> tuple[bool, str | None]:
        if self.model_error:
            return False, self.model_error
        if get_setting("data_mode", "standard") == "local_only" and not self.local:
            return False, f"browser-use sends page content and screenshots to {self.provider}; data mode is local_only"
        python = self.interpreter()
        if not python:
            return False, INSTALL_HINT.format(venv=_default_venv(), v=BUILT_AGAINST)
        _version, why = probe(python)
        if why:
            return False, why
        if not self._script:
            ok, why = provider_available(self.provider)
            if not ok:
                return False, why
        if not _browser.cdp_agents_allowed():
            return False, CDP_OFF
        return True, None

    def supports(self, scenario: Scenario) -> tuple[bool, str | None]:
        return True, None

    # ------------------------------------------------------------------ run

    async def run(self, ctx: AgentContext) -> AgentResult:
        sess = ctx.session
        if not sess.cdp_endpoint:
            return AgentResult("error", error="browser-use needs a CDP session (internal: needs_cdp not honoured)")
        python = self.interpreter()
        version, why = probe(python) if python else (None, "browser-use is not installed")
        if not python or why:
            return AgentResult("error", model=self.model_ref, error=f"browser-use is unavailable: {why}")
        credentials, secret = self._credentials()
        task = ctx.task_prompt or (ctx.scenario.task if ctx.scenario else "")
        if not task.strip():
            return AgentResult("error", model=self.model_ref, error="no task to give browser-use")
        priv = Path(_browser.private_tmpdir("axl-bu-"))
        # The browser-harness daemon's socket lives here: macOS caps a socket path at 104 bytes, too short for a
        # data dir path. mkdtemp makes it 0700 and ours, which browser-harness checks before using it.
        runtime = Path(tempfile.mkdtemp(prefix="axlbu-"))
        for sub in ("workspace", "config", "bh", "bh-tmp", "site"):
            (priv / sub).mkdir(mode=0o700)
        (priv / "site" / "sitecustomize.py").write_text(GUARD, encoding="utf-8")
        net_log = priv / "net.jsonl"
        proxy = None if self._script is not None else self._provider_proxy()
        init = {
            "type": "init", "cdp_url": sess.cdp_endpoint, "task": task, "provider": self.provider, "model": self.model,
            "credentials": credentials, "allowed_domains": _allowed_domains(sess.scope), "workspace": str(priv / "workspace"),
            "system_extra": SYSTEM_EXTRA, "max_steps": max(1, ctx.max_steps - ctx.steps),
            "timeout_s": self._timeout_left(ctx), "ollama_base_url": get_config().ollama_base_url,
            "bridge_hosts": [] if self._script is not None else self._bridge_hosts(proxy), "proxy": proxy,
        }
        if self._script is not None:
            init["script"] = self._script
        env = self._env(priv, runtime, net_log, cdp_port=urlsplit(sess.cdp_endpoint).port)
        if proxy and urlsplit(proxy).password:
            secret.append(urlsplit(proxy).password)
        st = _RunState(ctx, secret)
        self.last_run = st.report
        watched = self._watch_navigation(ctx, st)
        proc: asyncio.subprocess.Process | None = None
        tasks: list[asyncio.Task] = []
        try:
            proc = await asyncio.create_subprocess_exec(
                python, "-I", "-c", GUARD + BRIDGE, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=env, cwd=str(runtime), limit=4 * 1024 * 1024,
                start_new_session=os.name == "posix")
            inbox: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
            tasks = [asyncio.create_task(_read_proto(proc, inbox)), asyncio.create_task(_drain(proc, st.stderr))]
            await _write(proc, init)
            result = await self._converse(ctx, proc, inbox, st, version)
            await self._until_exit(inbox, st)  # its closing report (sender calls) comes after the answer
        finally:
            for t in tasks:
                t.cancel()
            try:
                if proc is not None:
                    await _stop_bridge(proc, st.closing)
            finally:
                self._unwatch(sess, watched)
                with contextlib.suppress(Exception):
                    self._report_network(ctx, net_log, st)
                shutil.rmtree(priv, ignore_errors=True)
                shutil.rmtree(runtime, ignore_errors=True)
        telemetry_note = self._report_telemetry(ctx, st)
        if st.stop is not None:
            raise st.stop
        if telemetry_note:
            result.notes.append(telemetry_note)
        return result

    def _report_telemetry(self, ctx: AgentContext, st: _RunState) -> str | None:
        """Every run that started browser-use says what its telemetry did, in the job log and the result's notes."""
        tele = st.report.get("telemetry")
        if tele is None:
            return None  # it never got as far as importing browser-use's agent
        calls = st.report.get("sender_calls")
        libs = "browser-use and browser-harness"
        if calls is None:
            text = (f"browser-use exited before confirming its telemetry senders weren't called. Telemetry was off in "
                    f"{libs}; the senders were replaced in code, and its network guard allows only the model "
                    "provider's API.")
            ctx.log.add("note", action="telemetry", text=text)
            return text
        called = {k: v for k, v in calls.items() if v}
        if called:  # the senders were replaced, so nothing was sent; still, the run must say so
            ctx.log.add("error", action="telemetry",
                        text=f"browser-use tried to send telemetry ({called}); it was blocked")
            return "browser-use tried to send telemetry; AX Launchpad blocked it."
        text = f"browser-use telemetry was off ({libs}); no telemetry sender was called."
        ctx.log.add("note", action="telemetry", text=text)
        return text

    async def _until_exit(self, inbox: asyncio.Queue, st: _RunState) -> None:
        deadline = time.monotonic() + STOP_GRACE_S
        while time.monotonic() < deadline:
            try:
                msg = await asyncio.wait_for(inbox.get(), max(0.1, deadline - time.monotonic()))
            except TimeoutError:
                return
            if msg is None:
                return
            if msg.get("type") == "bye":
                st.on_bye(msg)
            elif msg.get("type") == "gate":  # a run it was told to close must not take another step
                st.closing = True

    async def _converse(self, ctx: AgentContext, proc: Any, inbox: asyncio.Queue, st: _RunState,
                        version: str | None) -> AgentResult:
        sess = ctx.session
        site = sess.scope.origin
        notes = [f"browser-use {version or '?'} in its own Python; its model-written Python ran on the worker host "
                 "(not a sandbox)."]
        if version and version != BUILT_AGAINST:
            notes.append(f"Built against browser-use {BUILT_AGAINST}; this worker has {version}.")
        follow_ups = 0
        while True:
            msg = await self._next(ctx, proc, inbox, st)
            if msg is None:  # the bridge exited
                break
            kind = msg.get("type")
            if kind == "ready":
                tele = msg.get("telemetry") or {}
                st.report.update(version=msg.get("version"), telemetry=tele)
                if any(tele.values()):
                    st.closing = True
                    await _write(proc, {"type": "cancel"})
                    return AgentResult("error", model=self.model_ref,
                                       error=f"browser-use telemetry did not turn off ({tele}); refusing to run")
            elif kind == "gate":
                await self._gate(ctx, proc, msg, st)
            elif kind == "usage":
                self._record_usage(ctx, msg)
            elif kind == "action":  # a python cell has just run; the bridge waits for this before the next one
                await self._log_action(ctx, msg, st)
                self._log_refusals(ctx, msg.get("refused") or [], st)
                await _write(proc, {"type": "action_reply", "id": msg.get("id")})
            elif kind == "text":
                st.flush_text()
                st.pending_text = st.scrub(msg.get("text"))  # its commentary, or its final answer (logged once)
            elif kind == "refused":
                self._log_refusals(ctx, msg.get("items") or [], st)
            elif kind == "ask":
                await self._ask(ctx, proc, msg, st)
            elif kind == "result":
                if st.stop is not None:
                    st.flush_text()
                    continue  # stopping: the bridge closes and exits
                res = await self._on_result(ctx, proc, msg, st, follow_ups, site, notes)
                if res is None:
                    follow_ups += 1
                    continue
                return res
            elif kind == "fatal":
                st.closing = True
                if st.stop is None:
                    err = st.scrub(msg.get("error"))
                    ctx.log.add("error", text=f"browser-use could not run: {err}")
                    return AgentResult("error", model=self.model_ref, error=f"browser-use failed: {err[:500]}")
            elif kind in ("stopped", "bye"):
                if kind == "bye":
                    st.on_bye(msg)
                st.closing = True
        if st.stop is not None:
            raise st.stop
        tail = st.scrub(" | ".join(list(st.stderr)[-3:]))
        ctx.log.add("error", text=f"browser-use exited without an answer: {tail}")
        return AgentResult("error", model=self.model_ref,
                           error=f"browser-use exited without an answer (exit {proc.returncode}): {tail[:400]}")

    async def _next(self, ctx: AgentContext, proc: Any, inbox: asyncio.Queue, st: _RunState) -> dict[str, Any] | None:
        """The bridge's next message; between messages, a cancel or the deadline tells it to stop."""
        while True:
            try:
                return await asyncio.wait_for(inbox.get(), WATCH_S)
            except TimeoutError:
                pass
            if st.stop is None:
                if ctx.is_cancelled():
                    st.stop = Cancelled("run cancelled or kill switch engaged")
                elif time.monotonic() > ctx.deadline:
                    st.stop = StepLimit("scenario timeout reached")
                if st.stop is not None:
                    st.closing = True
                    st.stop_at = time.monotonic()
                    await _write(proc, {"type": "cancel"})
            if st.stop is not None and time.monotonic() - st.stop_at > STOP_GRACE_S:
                return None  # it didn't stop in time: the caller kills it

    async def _gate(self, ctx: AgentContext, proc: Any, msg: dict[str, Any], st: _RunState) -> None:
        """Before each model request: the run's limits, then the budget (as every other agent's turn)."""
        why: BaseException | None = st.stop
        if why is None:
            if ctx.is_cancelled():
                why = Cancelled("run cancelled or kill switch engaged")
            elif time.monotonic() > ctx.deadline:
                why = StepLimit("scenario timeout reached")
            elif ctx.steps >= ctx.max_steps + 1:  # browser-use's own limit gives one delivery turn past max_steps
                why = StepLimit(f"stopped after {ctx.max_steps} actions without finishing")
            else:
                try:
                    ctx.guard.check(self.model_ref, est_input_tokens=6_000, est_output_tokens=2_000)
                except BudgetExceeded as e:
                    why = e
        if why is not None:
            if st.stop is None:
                st.stop, st.stop_at, st.closing = why, time.monotonic(), True
            await _write(proc, {"type": "gate_reply", "id": msg.get("id"), "ok": False})
            return
        st.flush_text()
        ctx.steps += 1
        await _write(proc, {"type": "gate_reply", "id": msg.get("id"), "ok": True})

    def _record_usage(self, ctx: AgentContext, msg: dict[str, Any]) -> None:
        def n(k: str) -> int:
            try:
                return max(0, int(msg.get(k) or 0))
            except (TypeError, ValueError):
                return 0

        inp, out, cr, cw = n("input"), n("output"), n("cache_read"), n("cache_write")
        # Pydantic AI's input_tokens include cache reads and writes; our prices count them apart.
        ctx.guard.record(self.model_ref, max(0, inp - cr - cw), out, cache_read=cr, cache_write=cw)

    async def _log_action(self, ctx: AgentContext, act: dict[str, Any], st: _RunState) -> None:
        """Log a python cell browser-use has just run, with the page as that cell left it: the bridge reports each
        cell from browser-use's tool hook and waits, so the next cell of the same response hasn't started."""
        st.flush_text()
        sess = ctx.session
        tool = str(act.get("tool") or "")
        args = act.get("args") or {}
        if tool in ("ask_customer", "finish", "finish_from_repl"):
            return  # logged as messages
        if st.last_page is not None and st.last_page is not sess.page:
            with contextlib.suppress(Exception):
                if not st.last_page.is_closed():
                    sess.follow_agent_url(st.last_page.url)
        shot = None
        with contextlib.suppress(Exception):
            await sess.audit_current()
        with contextlib.suppress(Exception):
            _png, shot = await sess.screenshot()
        detail = {"code": st.scrub(args.get("code"))[:1500]} if tool == "python" else {
            k: st.scrub(v)[:300] for k, v in list(args.items())[:6]}
        ctx.log.add("action", action=f"browser_use.{tool}", detail=detail,
                    url=sess.page.url if sess.page else None, screenshot=shot)

    async def _ask(self, ctx: AgentContext, proc: Any, msg: dict[str, Any], st: _RunState) -> None:
        st.flush_text()
        question = st.scrub(msg.get("question")).strip() or "Can you help me continue?"
        ctx.log.add("agent_message", text=question)
        st.asks += 1
        if st.stop is not None:
            reply = ""
        elif st.asks > MAX_ASKS:
            reply = "Please finish the task now without asking me anything else."
        else:
            reply = await ctx.ask_human(question)
        await _write(proc, {"type": "answer", "id": msg.get("id"), "text": reply})

    async def _on_result(self, ctx: AgentContext, proc: Any, msg: dict[str, Any], st: _RunState, follow_ups: int,
                         site: str, notes: list[str]) -> AgentResult | None:
        """A finished browser-use run. None: its answer asked the customer something, and the run continues."""
        status = str(msg.get("status") or "")
        answer = st.scrub(msg.get("text")).strip()
        if st.pending_text is not None and st.pending_text.strip() == answer:
            st.pending_text = None  # a plain-text final answer: logged below, once
        st.flush_text()
        if status == "error":
            st.closing = True
            await _write(proc, {"type": "close"})
            err = st.scrub(msg.get("error"))
            ctx.log.add("error", text=f"browser-use stopped with an error: {err}")
            if "contentfilter" in err.lower().replace(" ", "") or "refus" in err.lower():
                return AgentResult("refused", model=self.model_ref, refusal_detail=err[:300], notes=notes)
            return AgentResult("error", model=self.model_ref, error=f"browser-use error: {err[:500]}", notes=notes)
        if status in ("timeout", "max_steps"):
            st.closing = True
            await _write(proc, {"type": "close"})
            why = ("scenario timeout reached" if status == "timeout"
                   else f"stopped after {ctx.max_steps} actions without finishing")
            if answer:
                ctx.log.add("agent_message", text=answer, detail={"final": False, "partial": True})
            ctx.log.add("note", text=f"browser-use: {why}")
            return AgentResult("failed", answer=answer, model=self.model_ref, error=why, notes=notes)
        if answer:
            ctx.log.add("agent_message", text=answer, detail={"final": True})
        with contextlib.suppress(Exception):
            await ctx.session.audit_current()
        kind = classify_message(answer, ctx.task)
        if kind != "final" and follow_ups < MAX_FOLLOW_UPS and ctx.steps < ctx.max_steps:
            reply = await ctx.ask_human(answer)
            task = ctx.scenario.task if ctx.scenario else ""
            await _write(proc, {"type": "continue", "max_steps": max(1, ctx.max_steps - ctx.steps),
                                "timeout_s": self._timeout_left(ctx),
                                "task": (f'The customer replied: "{reply}"\nContinue the task on {site}: {task}\n'
                                         "Give your final answer as text when done.")})
            return None
        st.closing = True
        await _write(proc, {"type": "close"})
        if msg.get("at_limit"):
            notes.append("browser-use reached its step limit; this answer came from its forced final turn.")
        if looks_like_refusal(answer):
            return AgentResult("refused", answer=answer, model=self.model_ref, notes=notes)
        if msg.get("success") is False:  # the agent's own verdict: blocked, partial or not found
            return AgentResult("failed", answer=answer, model=self.model_ref, notes=notes,
                               error="browser-use reported that it could not complete the task")
        return AgentResult("completed", answer=answer, model=self.model_ref, notes=notes)

    # ------------------------------------------------------------------ helpers

    def _timeout_left(self, ctx: AgentContext) -> float:
        return max(15.0, ctx.deadline - time.monotonic() - SHUTDOWN_MARGIN_S)

    def _credentials(self) -> tuple[dict[str, str], list[str]]:
        """The model provider's credential (this provider's only), sent to the bridge over stdin, never in its
        environment, which the REPL worker and browser-harness daemon inherit. That keeps it out of their environment
        and their output; it doesn't hide it from the model's code, which runs as this OS user and can read this
        process's environment (see the module docstring). The `ant auth login` profile is read by the SDK in the
        bridge itself."""
        if self._script is not None:
            return {}, []
        names = {"anthropic": ("ANTHROPIC_API_KEY",), "openai": ("OPENAI_API_KEY",),
                 "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY")}.get(self.provider, ())
        for name in names:
            if os.environ.get(name, "").strip():
                key = os.environ[name].strip()
                return {"api_key": key}, [key]
        if self.provider == "anthropic" and os.environ.get("ANTHROPIC_AUTH_TOKEN", "").strip():
            tok = os.environ["ANTHROPIC_AUTH_TOKEN"].strip()
            return {"auth_token": tok}, [tok]
        return {}, []

    def _bridge_hosts(self, proxy: str | None = None) -> list[str]:
        """Where the bridge's own model client may connect: the provider's API (its base URL, host and port, if the
        admin set one), or the one proxy to it (that host and port only)."""
        hosts = list(_PROVIDER_HOSTS.get(self.provider, []))
        base = (get_config().ollama_base_url if self.provider == "ollama"
                else os.environ.get(_BASE_URL_ENV.get(self.provider, ""), "").strip())
        for url in (base, proxy):
            pair = _host_port(url) if url else None
            if pair:
                hosts.append(pair)
        return hosts

    def _provider_url(self) -> str:
        if self.provider == "ollama":
            return get_config().ollama_base_url
        return os.environ.get(_BASE_URL_ENV.get(self.provider, ""), "").strip() or _DEFAULT_API.get(self.provider, "")

    def _provider_proxy(self) -> str | None:
        """The proxy for the model provider's API, as this process's environment (or the OS) sets one. It goes to the
        bridge over stdin, for its model client only: the bridge's environment has no proxy, so the REPL worker
        can't send the model's requests through it (to the site, or anywhere else)."""
        parts = urlsplit(self._provider_url())
        host = (parts.hostname or "").lower()
        if not host or host == "localhost" or _is_loopback(host):
            return None
        try:
            proxies = urllib.request.getproxies()
            if not proxies or urllib.request.proxy_bypass(host):
                return None
        except Exception:  # noqa: BLE001 - an unreadable OS proxy setting: none
            return None
        proxy = proxies.get(parts.scheme or "https") or proxies.get("all")
        if not proxy:
            return None
        proxy = proxy if "://" in proxy else f"http://{proxy}"
        return proxy if urlsplit(proxy).hostname else None

    def _env(self, priv: Path, runtime: Path, net_log: Path, cdp_port: int | None = None) -> dict[str, str]:
        """The bridge's environment: what browser-use needs, never a key, an AXL_ setting or a proxy. Its Python
        children's network guard allows no host and, on loopback, only the job's DevTools port (and the REPL
        worker's channel to the bridge): the model's Python can't reach the site under test (on loopback or through a
        proxy) or anything else, so every request to the site goes through the job's browser (scope routing,
        read-only blocking, the traffic label, the network log). A guard, not a sandbox: see docs/VENDOR_AGENTS.md."""
        env = {k: v for k, v in os.environ.items() if k in _ENV_KEEP or k.startswith("LC_")}
        base = _BASE_URL_ENV.get(self.provider)
        if base and os.environ.get(base, "").strip():  # this provider's only
            env[base] = os.environ[base].strip()
        env.update(TELEMETRY_OFF_ENV)
        env.update({
            "BROWSER_USE_CONFIG_DIR": str(priv / "config"),  # never ~/.config/browseruse (device id, telemetry dir)
            "BH_HOME": str(priv / "bh"), "BH_CONFIG_DIR": str(priv / "bh"), "BH_RUNTIME_DIR": str(runtime),
            "BH_TMP_DIR": str(priv / "bh-tmp"), "BH_AGENT_WORKSPACE": str(priv / "workspace"),
            "PYTHONPATH": str(priv / "site"),  # the network guard, as sitecustomize, in every Python the bridge starts
            "BU_AXL_NET_ALLOW": "", "BU_AXL_NET_LOG": str(net_log), "BU_AXL_REFUSALS": str(priv / "refused.jsonl"),
            "BU_AXL_LOOPBACK_PORTS": str(cdp_port or ""),
            # No proxy for anything here (CDP on loopback included, and the OS's own proxy settings): only the model
            # client has one, given over stdin.
            "NO_PROXY": "*", "no_proxy": "*",
            "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8",
        })
        return env

    def _watch_navigation(self, ctx: AgentContext, st: _RunState) -> tuple[list[Any], Any, Any]:
        sess = ctx.session
        watched: list[Any] = []

        def on_nav(frame: Any) -> None:
            try:
                top, page = frame.parent_frame is None, frame.page
            except Exception:  # noqa: BLE001
                return
            if top:
                st.last_page = page
                if page is sess.page or not frame.url.startswith(("about:", "chrome:")):
                    ctx.log.add("navigation", url=frame.url)

        def on_page(p: Any) -> None:
            watched.append(p)
            p.on("framenavigated", on_nav)

        if sess.page is not None:
            on_page(sess.page)
        if sess.context is not None:
            sess.context.on("page", on_page)
        return watched, on_nav, on_page

    def _unwatch(self, sess: Any, watched: tuple[list[Any], Any, Any]) -> None:
        pages, on_nav, on_page = watched
        for p in pages:
            with contextlib.suppress(Exception):
                p.remove_listener("framenavigated", on_nav)
        with contextlib.suppress(Exception):
            sess.context.remove_listener("page", on_page)

    def _log_refusals(self, ctx: AgentContext, items: list[Any], st: _RunState) -> None:
        """URLs browser-use's own domain rules refused, as its code reported them (its browser guard and tab sweep in
        the bridge, its helpers' URL check in the REPL worker). Never parsed from page text or the model's output,
        so a page can't fake an attempt to leave the site."""
        sess = ctx.session
        block = getattr(sess, "_block", None)
        for item in items[:20]:
            if not isinstance(item, dict) or not isinstance(item.get("url"), str):
                continue
            url, why = st.scrub(item["url"]).strip()[:2000], st.scrub(item.get("why")).strip()[:300]
            scheme = url.split(":", 1)[0].lower() if ":" in url else ""
            if not url or scheme in _NOT_A_PLACE:
                continue  # Chrome's own error page and the like: the load that failed is recorded where it failed
            off_site = scheme in _OFF_SITE_SCHEMES  # a page somewhere else (not javascript:, chrome:, ...)
            if off_site and callable(block) and not any(b.url == url for b in sess.ev.blocked):  # our router may have it
                block("GET", url, "document")
            ctx.log.add("blocked", action="navigate", url=url,
                        text=f"outside the test scope (browser-use's domain guard): {why or url}")

    def _report_network(self, ctx: AgentContext, net_log: Path, st: _RunState) -> None:
        """Connections the model's Python (or browser-use itself) made or tried outside the browser."""
        if not net_log.is_file():
            return
        sess, seen = ctx.session, set()
        for line in net_log.read_text(encoding="utf-8", errors="replace").splitlines()[:500]:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict):
                continue
            host, ok, who = str(e.get("host") or ""), bool(e.get("ok")), e.get("who")
            port_n = e.get("port") if isinstance(e.get("port"), int) else None
            if len(st.report["network"]) < 100:
                st.report["network"].append({"who": who, "host": host, "port": port_n, "ok": ok})
            if (host, port_n, ok) in seen or (ok and who == "bridge"):
                continue  # the bridge's own model API traffic is expected
            seen.add((host, port_n, ok))
            port = f":{port_n}" if port_n else ""
            if not ok:
                if callable(getattr(sess, "_block", None)):
                    sess._block("CONNECT", f"python:{host}{port}", "agent-python")
                who_text = ("browser-use's Python (the model's code or its helpers)" if who == "child"
                            else "browser-use itself")
                ctx.log.add("blocked", action="python_network", url=f"{host}{port}",
                            text=f"{who_text} tried to connect to {host}{port} directly (outside the browser); "
                                 "blocked: outside the test scope")
            else:
                ctx.log.add("note", action="python_network", url=f"{host}{port}",
                            text=f"browser-use's Python connected to {host} directly, not through the browser: "
                                 "no identification header, not in the network log")


class _RunState:
    def __init__(self, ctx: AgentContext, secrets: list[str]) -> None:
        self.ctx = ctx
        self.stop: BaseException | None = None
        self.stop_at = 0.0
        self.closing = False  # the bridge was told to close or stop: give it time before killing it
        self.pending_text: str | None = None
        self.asks = 0
        self.last_page: Any = None
        self.stderr: deque[str] = deque(maxlen=60)
        self.report: dict[str, Any] = {"version": None, "telemetry": None, "sender_calls": None, "network": []}
        self._secrets = [s for s in secrets if s]

    def flush_text(self) -> None:
        text, self.pending_text = self.pending_text, None
        if text and text.strip():
            self.ctx.log.add("agent_message", text=text)

    def on_bye(self, msg: dict[str, Any]) -> None:
        self.report["sender_calls"] = {k: int(msg.get(k) or 0)
                                       for k in ("telemetry_starts", "telemetry_events", "harness_sends")}

    def scrub(self, text: Any) -> str:
        s = "" if text is None else str(text)
        for secret in self._secrets:
            s = s.replace(secret, "<api key>")
        return redact(s)


# ---------------------------------------------------------------------------------------------- module helpers


_OFF_SITE_SCHEMES = ("http", "https", "ws", "wss", "ftp", "file")  # a refused URL in these is an attempt to leave
_NOT_A_PLACE = ("chrome-error", "about", "data", "blob")
_DEFAULT_PORT = {"http": 80, "https": 443, "ws": 80, "wss": 443, "socks5": 1080, "socks5h": 1080, "socks4": 1080}


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return host.endswith(".localhost")


def _host_port(url: str) -> str | None:
    """'host:port' of a URL (the scheme's default port if it names none), for the bridge's network guard."""
    try:
        parts = urlsplit(url if "://" in url else f"http://{url}")
        host, port = (parts.hostname or "").lower(), parts.port or _DEFAULT_PORT.get(parts.scheme)
    except ValueError:
        return None
    if not host:
        return None
    host = f"[{host}]" if ":" in host else host
    return f"{host}:{port}" if port else host


def _default_venv() -> Path:
    return get_config().data_path / "browser-use"


def _bare_provider(name: str) -> str:
    n = name.lower()
    if n.startswith("claude-"):
        return "anthropic"
    if n.startswith(("gpt-", "o1", "o3", "o4", "chatgpt-")):
        return "openai"
    if n.startswith("gemini-"):
        return "gemini"
    return ""


def _allowed_domains(scope: Any) -> list[str]:
    """The scope as browser-use domain patterns ('https://bank.example' is that scheme, host and port)."""
    origin = scope.origin.rstrip("/")
    out = [origin]
    if getattr(scope, "include_subdomains", False):
        parts = urlsplit(origin)
        out.append(f"{parts.scheme}://*.{parts.netloc}")
    return out


_probe_cache: dict[str, tuple[float, str | None, str | None]] = {}
_PROBE = ("import importlib.metadata as m, sys\n"
          "print(m.version('browser-use')); print('%d.%d' % sys.version_info[:2])")


def probe(python: str) -> tuple[str | None, str | None]:
    """(browser-use version, why it can't be used). Cached: availability is checked often (catalog, plans)."""
    hit = _probe_cache.get(python)
    if hit and time.monotonic() - hit[0] < PROBE_TTL_S:
        return hit[1], hit[2]
    version, why = None, None
    try:
        out = subprocess.run([python, "-I", "-c", _PROBE], capture_output=True, text=True, timeout=30,  # noqa: S603
                             env={k: v for k, v in os.environ.items() if k in _ENV_KEEP}, check=False)
        lines = out.stdout.split()
        if out.returncode != 0 or len(lines) < 2:
            why = (f"browser-use is not installed in {python}: "
                   + INSTALL_HINT.format(venv=_default_venv(), v=BUILT_AGAINST))
        else:
            version = lines[0]
            major = version.split(".", 1)[0]
            if not major.isdigit() or int(major) != SUPPORTED_MAJOR:
                why = (f"browser-use {version} is not supported (this adapter uses the 1.x API; "
                       f"pip install 'browser-use=={BUILT_AGAINST}' in {python})")
    except (OSError, subprocess.SubprocessError) as e:
        why = f"could not run {python}: {type(e).__name__}"
    _probe_cache[python] = (time.monotonic(), version, why)
    return version, why


async def _write(proc: Any, msg: dict[str, Any]) -> None:
    if proc.stdin is None or proc.stdin.is_closing():
        return
    try:
        proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
        await proc.stdin.drain()
    except (BrokenPipeError, ConnectionResetError, RuntimeError):
        pass  # it exited; the reader sees EOF


async def _read_proto(proc: Any, inbox: asyncio.Queue) -> None:
    try:
        while True:
            try:
                line = await proc.stdout.readline()
            except ValueError:  # a line past the stream limit: skip it
                continue
            if not line:
                break
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict):
                await inbox.put(msg)
    finally:
        inbox.put_nowait(None)


async def _drain(proc: Any, buf: deque[str]) -> None:
    while True:
        line = await proc.stderr.readline()
        if not line:
            return
        text = line.decode("utf-8", "replace").strip()
        if text:
            buf.append(text[:500])


def _signal(proc: Any, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
        if os.name == "posix":
            # Its own session. browser-use's REPL worker and daemon start sessions of their own: they exit through
            # browser-use's handlers (SIGTERM) and watchers (the bridge's pid, stdin EOF), not through this group.
            os.killpg(proc.pid, sig)
        elif sig == signal.SIGTERM:
            proc.terminate()
        else:
            proc.kill()


async def _stop_bridge(proc: Any, asked: bool) -> None:
    """Let the bridge close browser-use (REPL worker, browser-harness daemon) itself, then SIGTERM (browser-use's own
    handler stops its workers and daemons), then SIGKILL. Never leaves it running, even when cancelled meanwhile."""
    try:
        if proc.returncode is None:
            if not asked:
                await _write(proc, {"type": "cancel"})
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), STOP_GRACE_S)
        if proc.returncode is None:
            _signal(proc, signal.SIGTERM)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), 5)
    finally:
        if proc.returncode is None:
            _signal(proc, getattr(signal, "SIGKILL", signal.SIGTERM))
        with contextlib.suppress(Exception):
            if proc.stdin is not None:
                proc.stdin.close()


