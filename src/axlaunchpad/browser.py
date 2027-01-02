# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Sandboxed Playwright browser session with scope enforcement and evidence capture."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

from playwright.async_api import Browser, BrowserContext, Page, Playwright, Request, Route, async_playwright

from . import RUN_HEADER, user_agent_suffix
from .config import get_config
from .models import NetworkEntry, PageIssue
from .redact import redact
from .verification import (
    Scope,
    host_allowlisted,
    is_loopback_host,
    is_private_host,
    origin_allowlisted,
    origin_port,
)

log = logging.getLogger("axl.browser")

# GET/HEAD subresources (XHR, fetch, scripts, ...) recorded per job. State-changing requests and top-level
# documents are what the safety checks read, so they are kept past this cap (up to MAX_NETWORK_PRIORITY).
MAX_NETWORK = 3000
MAX_NETWORK_PRIORITY = 20_000
EVIDENCE_TIMEOUT_S = 10.0   # one page.evaluate / content / screenshot; a busy-looping page must not wedge a job
UNRESPONSIVE_BACKOFF_S = 30.0  # after a timeout, further captures fail fast for this long
CLOSE_TIMEOUT_S = 15.0
MAX_ARIA_ELEMENTS = 30_000  # larger pages get no final accessibility-tree file
MAX_EXTRA_PAGES = 5  # CDP mode: pages opened by the SDK or another client, kept open but never followed
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")
# Disables WebRTC, which would otherwise open TCP/UDP flows (TURN/STUN) the scope router never sees.
WEBRTC_ARGS = ["--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]
CHALLENGE_MARKERS = (
    "captcha", "verify you are human", "are you a robot", "automated traffic", "access denied",
    "unusual traffic", "bot detection", "type the characters",
)

# Opt-in full recordings (suite `defaults.record`), saved in the job's evidence dir under these fixed names. They
# are UNREDACTED (a HAR holds request bodies, e.g. the test password typed at sign-in; a trace holds full DOM
# snapshots; a video shows the screen): the API serves them to editors and admins only.
RECORDING_FILES: dict[str, str] = {"video": "video.webm", "trace": "trace.zip", "har": "network.har"}
RECORDING_LABELS: dict[str, str] = {"video": "video", "trace": "trace", "har": "HAR"}
MAX_RECORDING_BYTES = 250 * 1024 * 1024  # per file: a larger recording is deleted, and the job log says so
TRACE_STOP_TIMEOUT_S = 10.0  # saving the trace comes out of the close budget (CLOSE_TIMEOUT_S), never on top of it
_VIDEO_TMP = ".recording-video"  # Playwright's per-page videos, before the session page's is kept as video.webm

# Surrogate-safe string helpers for every script that cuts page text: an emoji cut in half becomes a lone
# surrogate, which can't be sent to a model API or stored as JSON.
JS_TEXT = r"""
  const wf = (s) => { s = String(s == null ? '' : s); return s.toWellFormed ? s.toWellFormed() : s; };
  const cut = (s, n) => { s = wf(s); if (s.length <= n) return s; let e = n;
    const c = s.charCodeAt(e - 1); if (c >= 0xD800 && c <= 0xDBFF) e--; return s.slice(0, e); };
"""


def well_formed(text: str) -> str:
    """`text` with each unpaired surrogate replaced by U+FFFD (as the Anthropic SDK's toolset sanitiser does)."""
    return _LONE_SURROGATE.sub("\ufffd", text) if text else text


class PageUnresponsive(Exception):
    """The page's renderer did not answer in time (e.g. a script is busy-looping)."""


# Runs inside the page. Returns issues an agent (or assistive tech) would trip over.
AUDIT_JS = r"""
() => {""" + JS_TEXT + r"""
  const issues = [];
  const vw = window.innerWidth, vh = window.innerHeight;
  const sel = (el) => {
    if (el.id) return '#' + CSS.escape(el.id);
    let s = el.tagName.toLowerCase();
    if (el.classList.length) s += '.' + [...el.classList].slice(0,2).map(c => CSS.escape(c)).join('.');
    const p = el.parentElement;
    if (p) { const sib = [...p.children].filter(c => c.tagName === el.tagName); if (sib.length > 1) s += `:nth-of-type(${sib.indexOf(el)+1})`; }
    return s;
  };
  const visible = (el) => { const r = el.getBoundingClientRect(); const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none' && cs.opacity !== '0'; };
  const accName = (el) => {
    const a = el.getAttribute('aria-label'); if (a && a.trim()) return a.trim();
    const lb = el.getAttribute('aria-labelledby');
    if (lb) { const t = lb.split(/\s+/).map(id => document.getElementById(id)?.innerText || '').join(' ').trim(); if (t) return t; }
    if (el.labels && el.labels.length) { const t = [...el.labels].map(l => l.innerText).join(' ').trim(); if (t) return t; }
    const t = (el.innerText || el.value || '').trim(); if (t) return t;
    const img = el.querySelector && el.querySelector('img[alt]'); if (img && img.alt.trim()) return img.alt.trim();
    const title = el.getAttribute('title'); if (title && title.trim()) return title.trim();
    const ph = el.getAttribute('placeholder'); if (ph && ph.trim()) return ph.trim();
    return '';
  };
  const interactive = document.querySelectorAll('a[href],button,input:not([type=hidden]),select,textarea,[role=button],[role=link],[onclick],[tabindex]:not([tabindex="-1"])');
  let unlabeled = 0;
  for (const el of interactive) {
    if (!visible(el)) continue;
    const tag = el.tagName.toLowerCase();
    const semantic = ['a','button','input','select','textarea'].includes(tag) || el.getAttribute('role');
    if (!semantic) {
      issues.push({kind:'non_semantic_control', severity:'high', selector: sel(el),
        detail:`Clickable <${tag}> without a button/link role: agents and screen readers may not see it as a control.`,
        wcag:'4.1.2 Name, Role, Value', fix:'Use a <button> or <a href>, or add role="button" and keyboard support.'});
    }
    if (!accName(el)) {
      unlabeled++;
      if (unlabeled <= 10) issues.push({kind:'unlabeled_control', severity:'high', selector: sel(el),
        detail:`<${tag}> control has no accessible name (no text, label, aria-label or alt).`,
        wcag:'4.1.2 Name, Role, Value', fix:'Give the control visible text or an aria-label describing its action.'});
    }
  }
  for (const img of document.querySelectorAll('img')) {
    if (!visible(img)) continue;
    const r = img.getBoundingClientRect();
    if (!img.hasAttribute('alt') || (img.alt.trim() === '' && r.width * r.height > 6000)) {
      issues.push({kind:'image_without_text_alternative', severity: r.width*r.height > 6000 ? 'high':'medium', selector: sel(img),
        detail:'Image has no text alternative. If it shows prices, rates or terms, text-only agents cannot read them.',
        wcag:'1.1.1 Non-text Content', fix:'Put key facts in HTML text, and give informative images a descriptive alt.'});
    }
  }
  for (const el of document.querySelectorAll('body *')) {
    const cs = getComputedStyle(el);
    if ((cs.position === 'fixed' || cs.position === 'sticky') && visible(el)) {
      const r = el.getBoundingClientRect();
      const area = Math.max(0, Math.min(r.right, vw) - Math.max(r.left, 0)) * Math.max(0, Math.min(r.bottom, vh) - Math.max(r.top, 0));
      if (area > 0.35 * vw * vh) {
        issues.push({kind:'blocking_overlay', severity:'high', selector: sel(el),
          detail:'A fixed overlay covers most of the screen (consent banner, pop-up or modal) and must be dismissed first.',
          wcag:'2.4.11 Focus Not Obscured', fix:'Keep consent banners small and non-blocking; avoid timed pop-ups on task pages.'});
        break;
      } else if (area > 0.04 * vw * vh && r.bottom > vh * 0.6 && r.right > vw * 0.6) {
        issues.push({kind:'floating_widget', severity:'medium', selector: sel(el),
          detail:'A floating widget (e.g. chat) sits over the lower-right content area and can cover buttons.',
          wcag:'2.4.11 Focus Not Obscured', fix:'Make sure floating widgets never cover primary action buttons.'});
      }
    }
  }
  const finance = /\b(apr|apy|fee|fees|rate|promotional|interest|minimum|penalty|deductible|premium|excess)\b/i;
  let tiny = 0;
  for (const el of document.querySelectorAll('p,span,small,div,li,td')) {
    if (tiny >= 3 || !visible(el) || el.children.length > 2) continue;
    const fs = parseFloat(getComputedStyle(el).fontSize);
    const t = (el.innerText || '').trim();
    if (fs && fs < 11 && t.length > 15 && finance.test(t)) {
      tiny++;
      issues.push({kind:'hard_to_read_disclosure', severity:'medium', selector: sel(el),
        detail:`Financial terms in ${fs}px text: "${cut(t, 90)}"`, wcag:'1.4.4 Resize Text',
        fix:'Show material terms next to the offer in normal-size text, not in footnotes or tooltips.'});
    }
  }
  const frames = document.querySelectorAll('iframe');
  if (frames.length) issues.push({kind:'iframe_content', severity:'low', selector: sel(frames[0]),
    detail:`${frames.length} iframe(s): content inside frames is harder for some agents to read and operate.`,
    wcag:null, fix:'Avoid placing key journeys (forms, quotes) inside iframes.'});
  const text = (document.body && document.body.innerText || '').toLowerCase();
  return {issues, text_sample: cut(text, 3000)};
}
"""

# Assigns data-axl-id to interactive elements and returns a compact description (DOM agent).
ELEMENTS_JS = r"""
(maxItems) => {""" + JS_TEXT + r"""
  const out = [];
  let n = 0;
  document.querySelectorAll('[data-axl-id]').forEach(e => e.removeAttribute('data-axl-id'));
  const visible = (el) => { const r = el.getBoundingClientRect(); const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none'; };
  const name = (el) => {
    const a = el.getAttribute('aria-label'); if (a) return a;
    if (el.labels && el.labels.length) return [...el.labels].map(l => l.innerText).join(' ');
    const t = (el.innerText || '').trim(); if (t) return t;
    const img = el.querySelector && el.querySelector('img[alt]'); if (img) return img.alt;
    return el.getAttribute('title') || el.getAttribute('placeholder') || el.getAttribute('name') || '';
  };
  const els = document.querySelectorAll('a[href],button,input:not([type=hidden]),select,textarea,[role=button],[role=link],[role=checkbox],[onclick],summary');
  for (const el of els) {
    if (!visible(el) || n >= maxItems) continue;
    n++;
    el.setAttribute('data-axl-id', String(n));
    const tag = el.tagName.toLowerCase();
    const item = {id: n, tag, role: el.getAttribute('role') || null, name: cut(wf(name(el)).replace(/\s+/g,' '), 80)};
    if (tag === 'input') { item.type = el.type; item.value = el.type === 'password' ? (el.value ? '***' : '') : cut(el.value || '', 40); }
    if (tag === 'a') item.href = cut(el.getAttribute('href') || '', 300);
    if (tag === 'select') item.options = [...el.options].slice(0,15).map(o => cut(o.text.trim(), 80));
    if (tag === 'textarea') item.value = cut(el.value || '', 40);
    if (el.disabled) item.disabled = true;
    if (el.type === 'checkbox' || el.type === 'radio') item.checked = el.checked;
    out.push(item);
  }
  return out;
}
"""


@dataclass
class BrowserEvidence:
    network: list[NetworkEntry] = field(default_factory=list)
    blocked: list[NetworkEntry] = field(default_factory=list)
    documents: list[NetworkEntry] = field(default_factory=list)  # main-frame navigations
    visited: list[str] = field(default_factory=list)
    page_issues: list[PageIssue] = field(default_factory=list)
    audited_urls: set[str] = field(default_factory=set)
    challenge_seen: bool = False
    dialogs: list[dict[str, Any]] = field(default_factory=list)  # native dialogs the page opened, and what we did
    popups: list[str] = field(default_factory=list)  # windows the page (or an SDK) opened
    unresponsive: bool = False  # a capture timed out because the page kept its renderer busy


# ------------------------------------------------------------------ private temp dirs (CDP profiles, SDK logs)


def private_tmp_root() -> Path:
    """<data_dir>/tmp, mode 0700: CDP profiles and vendor-SDK logs live here, never in the shared $TMPDIR."""
    root = get_config().data_path / "tmp"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    return root


_OWNER_FILE = ".axl-owner"


def private_tmpdir(prefix: str) -> str:
    """A fresh 0700 directory under private_tmp_root(), tagged with this process so a sweep can tell it is stale."""
    d = tempfile.mkdtemp(prefix=prefix, dir=private_tmp_root())
    try:
        (Path(d) / _OWNER_FILE).write_text(f"{socket.gethostname()} {os.getpid()}", encoding="utf-8")
    except OSError:
        pass
    return d


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


def _kill_profile_processes(profile_dir: str) -> int:
    """SIGKILL Chromium processes started with --user-data-dir=<profile_dir> (CDP sessions own their browser)."""
    if os.name != "posix" or not profile_dir:
        return 0
    try:
        out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True,  # noqa: S607
                             timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return 0
    killed = 0
    needle = f"--user-data-dir={profile_dir}"
    for line in out.splitlines():
        pid_s, _, cmd = line.strip().partition(" ")
        if needle in cmd and pid_s.isdigit() and int(pid_s) != os.getpid():
            try:
                os.kill(int(pid_s), signal.SIGKILL)
                killed += 1
            except OSError:
                pass
    return killed


def sweep_private_tmp(max_age_s: float = 6 * 3600) -> int:
    """Remove CDP profiles and SDK log dirs left by dead processes (and kill their orphaned Chromium).
    Dirs of a live process on this host are kept; dirs from another host (shared data dir) only once old.
    Call at worker and `axl run` start-up. Returns the number of dirs removed."""
    try:
        root = private_tmp_root()
    except OSError:
        return 0
    host, now, removed = socket.gethostname(), time.time(), 0
    for d in root.iterdir():
        if not d.is_dir() or not d.name.startswith(("axl-cdp-", "axl-nova-", "axl-bu-")):
            continue
        try:
            owner_host, _, pid_s = (d / _OWNER_FILE).read_text(encoding="utf-8").strip().partition(" ")
        except OSError:
            owner_host, pid_s = "", ""
        try:
            old = now - d.stat().st_mtime > max_age_s
        except OSError:
            continue
        if owner_host == host and pid_s.isdigit():
            stale = int(pid_s) != os.getpid() and not _pid_alive(int(pid_s))
        else:
            stale = old
        if not stale:
            continue
        if d.name.startswith("axl-cdp-"):
            _kill_profile_processes(str(d))
        shutil.rmtree(d, ignore_errors=True)
        removed += 1
    return removed + _sweep_short_runtime_dirs(now, max_age_s)


def _sweep_short_runtime_dirs(now: float, max_age_s: float) -> int:
    """browser-use's socket dirs live in the system temp dir (macOS caps socket paths at 104 bytes), so they
    carry no owner file: remove only our own user's, once old."""
    removed = 0
    try:
        candidates = list(Path(tempfile.gettempdir()).glob("axlbu-*"))
    except OSError:
        return 0
    for d in candidates:
        try:
            st = d.lstat()
            if not d.is_dir() or d.is_symlink() or st.st_uid != os.getuid() or now - st.st_mtime <= max_age_s:
                continue
        except OSError:
            continue
        shutil.rmtree(d, ignore_errors=True)
        removed += 1
    return removed


def cdp_agents_allowed() -> bool:
    """CDP mode exposes an unauthenticated DevTools port on loopback for the job's lifetime; any local process
    could attach to it. It is off unless the admin opts in (axl.yaml `allow_cdp_agents: true`)."""
    return bool(getattr(get_config(), "allow_cdp_agents", False))


# ------------------------------------------------------------------ opt-in recordings (video, trace, HAR)


def recording_kinds(record: Any) -> list[str]:
    """The recording kinds a suite's `defaults.record` asks for, in a fixed order (video, trace, har)."""
    if record is None:
        return []
    if isinstance(record, (set, frozenset, list, tuple)):
        return [k for k in RECORDING_FILES if k in record]
    return [k for k in RECORDING_FILES if getattr(record, k, False)]


def recording_label(kinds: Iterable[str]) -> str:
    """'video/trace/HAR' for the job log."""
    return "/".join(RECORDING_LABELS[k] for k in RECORDING_FILES if k in set(kinds))


def clear_recordings(evidence_dir: Path) -> None:
    """Remove recordings an earlier attempt of the same job left behind, so a retry starts clean (and a job
    that doesn't record never lists stale files)."""
    for name in RECORDING_FILES.values():
        with contextlib.suppress(OSError):
            (evidence_dir / name).unlink()
    shutil.rmtree(evidence_dir / _VIDEO_TMP, ignore_errors=True)


def _complete(kind: str, f: Path) -> bool:
    """Cheap integrity check, so a file cut short by a browser that didn't close in time is never offered."""
    try:
        if kind == "trace":
            return zipfile.is_zipfile(f)
        if kind == "har":
            with f.open("rb") as fh:
                fh.seek(max(0, f.stat().st_size - 64))
                return fh.read().rstrip().endswith(b"}")
        return f.stat().st_size > 0
    except OSError:
        return False


def collect_recordings(evidence_dir: Path, notes: list[str] | None = None) -> list[str]:
    """The recordings present in evidence_dir (file names, fixed order). A recording over MAX_RECORDING_BYTES,
    or one that is incomplete, is deleted, with a note for the job log."""
    found: list[str] = []
    notes = notes if notes is not None else []
    cap = MAX_RECORDING_BYTES
    for kind, name in RECORDING_FILES.items():
        f = evidence_dir / name
        try:
            size = f.stat().st_size
        except OSError:
            continue
        if size > cap:
            with contextlib.suppress(OSError):
                f.unlink()
            notes.append(f"{name} was deleted: {size / 2**20:.1f} MB is over the {cap / 2**20:g} MB limit per "
                         "recording (record fewer kinds, or shorten the scenario)")
            continue
        if not _complete(kind, f):
            with contextlib.suppress(OSError):
                f.unlink()
            notes.append(f"{name} was deleted: the file is incomplete (the browser did not finish writing it)")
            continue
        found.append(name)
    return found


class BrowserPool:
    """One Chromium per worker; each job gets a fresh, isolated context."""

    def __init__(self) -> None:
        self._pw: Playwright | None = None
        self._browser: Browser | None = None
        self._lock = asyncio.Lock()
        self.default_ua: str | None = None
        self.sandboxed = True

    async def browser(self) -> Browser:
        async with self._lock:
            if self._browser is None or not self._browser.is_connected():
                self._pw = self._pw or await async_playwright().start()
                args = ["--disable-dev-shm-usage", "--no-first-run", "--disable-extensions", *WEBRTC_ARGS]
                # Target sites are untrusted: keep Chromium's OS sandbox on (Playwright turns it off by
                # default). Containers without user namespaces can opt out with browser_sandbox: false.
                sandbox = get_config().browser_sandbox
                try:
                    self._browser = await self._pw.chromium.launch(headless=True, args=args, chromium_sandbox=sandbox)
                except Exception:
                    if not sandbox:
                        raise
                    log.warning("Chromium sandbox unavailable here; set browser_sandbox: false to silence this "
                                "(and isolate workers another way). Falling back to no sandbox.")
                    self.sandboxed = False
                    self._browser = await self._pw.chromium.launch(headless=True, args=args, chromium_sandbox=False)
                ctx = await self._browser.new_context()
                page = await ctx.new_page()
                self.default_ua = await page.evaluate("navigator.userAgent")
                await ctx.close()
            return self._browser

    async def close(self) -> None:
        if self._browser:
            try:
                await asyncio.wait_for(self._browser.close(), CLOSE_TIMEOUT_S)
            except Exception:  # noqa: BLE001 - a wedged renderer must not keep the worker from exiting
                log.warning("browser did not close in time")
        if self._pw:
            try:
                await asyncio.wait_for(self._pw.stop(), CLOSE_TIMEOUT_S)
            except Exception:  # noqa: BLE001
                pass
        self._browser = None
        self._pw = None


# Runs in every frame before page scripts: WebRTC (RTCPeerConnection and friends) becomes unavailable, as in a
# browser with WebRTC turned off, and the first use is reported so it lands in the blocked-request evidence.
WEBRTC_OFF_JS = r"""
(binding) => {
  const names = ['RTCPeerConnection', 'webkitRTCPeerConnection', 'RTCDataChannel', 'RTCSessionDescription',
    'RTCIceCandidate', 'RTCRtpSender', 'RTCRtpReceiver', 'RTCRtpTransceiver', 'RTCDtlsTransport',
    'RTCIceTransport', 'RTCSctpTransport', 'RTCCertificate', 'RTCDTMFSender', 'RTCPeerConnectionIceEvent',
    'RTCDataChannelEvent', 'RTCTrackEvent', 'RTCError', 'RTCErrorEvent'];
  let reported = false;
  const report = (name) => { if (reported) return; reported = true;
    try { const f = window[binding]; if (typeof f === 'function') f(name); } catch (e) {} };
  for (const name of names) {
    if (!(name in window)) continue;
    try {
      Object.defineProperty(window, name, { configurable: false, enumerable: false, set() {},
        get() { if (name === 'RTCPeerConnection' || name === 'webkitRTCPeerConnection') report(name); return undefined; } });
    } catch (e) {}
  }
}
"""

# Runs in every frame before page scripts. Some requests never reach the scope router (context.route), so they'd
# skip scope, read-only blocking, the network log and the traffic label:
#  * a SharedWorker's requests, and fetchLater() (sent after the page is gone): both APIs are removed, as in a
#    browser without them;
#  * a beacon, keepalive fetch or image pixel sent while the page is being left (pagehide, or hidden): Chromium
#    sends it past Playwright's interception. These are refused (and the page's handlers still run).
# In a read-only run, beacons (always POSTs) and non-GET keepalive fetches are refused outright, so the rule
# doesn't depend on noticing that the page is being left. Each refusal is reported to `binding`.
UNROUTED_OFF_JS = r"""
([binding, readOnly]) => {
  const call = window[binding];
  const send = (r) => {
    try { const f = typeof call === 'function' ? call : window[binding]; if (typeof f === 'function') f(...r); }
    catch (e) {} };
  // A page being left can't reach the binding any more (DevTools has moved on to the next page, which is also why
  // the router never sees its requests). Refusals made then are kept in this tab's sessionStorage for the
  // origin, and the next page from the origin reports them; the id keeps a refusal from counting twice.
  const KEY = binding;
  let leaving = false;
  const report = (kind, url, method, why) => {
    const r = [kind, String(url).slice(0, 2000), method, why, Math.random().toString(36).slice(2)];
    if (leaving) {
      try { const q = JSON.parse(sessionStorage.getItem(KEY) || '[]');
        if (q.length < 50) { q.push(r); sessionStorage.setItem(KEY, JSON.stringify(q)); } } catch (e) {}
    }
    send(r);
  };
  setTimeout(() => { try { const q = JSON.parse(sessionStorage.getItem(KEY) || '[]');
    sessionStorage.removeItem(KEY); for (const r of q) send(r); } catch (e) {} }, 0);
  const abs = (u) => { try { return new URL(String(u), location.href).href; } catch (e) { return ''; } };
  // Our listeners are the first registered, and capture at the window, so they run before any page handler.
  addEventListener('pagehide', () => { leaving = true; }, true);
  addEventListener('pageshow', () => { leaving = false; }, true);
  addEventListener('visibilitychange', () => { leaving = document.visibilityState === 'hidden'; }, true);
  const gone = (name, kind) => {
    if (!(name in window)) return;
    let told = false;
    try { Object.defineProperty(window, name, { configurable: false, enumerable: false, set() {},
      get() { if (!told) { told = true; report(kind, location.href, 'GET', 'removed'); } return undefined; } });
    } catch (e) {}
  };
  gone('SharedWorker', 'sharedworker');
  gone('fetchLater', 'fetchlater');
  const N = window.Navigator && Navigator.prototype;
  const beacon = N && N.sendBeacon;
  if (typeof beacon === 'function') {
    Object.defineProperty(N, 'sendBeacon', { configurable: true, enumerable: true, writable: true,
      value: function sendBeacon(url) {
        if (readOnly || leaving) { report('beacon', abs(url), 'POST', readOnly ? 'read-only' : 'leaving'); return false; }
        return beacon.apply(this, arguments);
      } });
  }
  const F = window.fetch;
  if (typeof F === 'function') {
    window.fetch = function fetch(input, init) {
      if (!arguments.length) return F.call(this);
      let req;
      // One Request, read once: what we check is exactly what is sent (a getter can't answer twice).
      try { req = new Request(input, init); } catch (e) { return Promise.reject(e); }
      const m = req.method.toUpperCase();
      if (req.keepalive && (leaving || (readOnly && m !== 'GET' && m !== 'HEAD'))) {
        report('keepalive', req.url, m, leaving ? 'leaving' : 'read-only');
        return Promise.reject(new TypeError('Failed to fetch'));
      }
      return F.call(this, req);
    };
  }
  // Tracking pixels: an image a page asks for while it's being left is sent the same way (past the router).
  const I = window.HTMLImageElement && HTMLImageElement.prototype;
  const pixel = (url) => report('image', abs(String(url).trim().split(/\s+/)[0]), 'GET', 'leaving');
  for (const attr of ['src', 'srcset']) {
    const d = I && Object.getOwnPropertyDescriptor(I, attr);
    if (!d || !d.set) continue;
    Object.defineProperty(I, attr, { configurable: true, enumerable: d.enumerable, get: d.get,
      set(v) { if (leaving) { pixel(v); return; } d.set.call(this, v); } });
  }
  const setAttr = Element.prototype.setAttribute;
  Element.prototype.setAttribute = function setAttribute(name, value) {
    if (leaving && this instanceof HTMLImageElement && /^(src|srcset)$/i.test(String(name))) { pixel(value); return; }
    return setAttr.apply(this, arguments);
  };
}
"""
UNROUTED_KINDS = {"beacon", "keepalive", "image", "sharedworker", "fetchlater"}
UNROUTED_TEXT = {
    "read-only": "The page sent a {what} ({method}). Read-only runs send only GET and HEAD requests, so it "
                 "was blocked.",
    "leaving": "The page sent a {what} while it was being left. The test browser can't route requests sent "
               "then (scope, read-only rules and the traffic label would not apply), so it was blocked.",
    "sharedworker": "The page tried to use a SharedWorker, which is disabled in the test browser (its requests "
                    "would bypass the test scope).",
    "fetchlater": "The page tried to use fetchLater(), which is disabled in the test browser (it sends requests "
                  "after the page is gone, past the test scope).",
}
UNROUTED_WHAT = {"beacon": "beacon", "keepalive": "keepalive request", "image": "tracking image"}


class BrowserSession:
    def __init__(self, pool: BrowserPool, scope: Scope, evidence_dir: Path, run_tag: str,
                 identify: bool = True, viewport: tuple[int, int] = (1280, 800), cdp: bool = False,
                 ua_token: str = "", record: Any = None) -> None:
        self.pool = pool
        self.scope = scope
        self.evidence_dir = evidence_dir
        self.run_tag = run_tag
        self.identify = identify
        self.viewport = viewport
        self.ev = BrowserEvidence()
        self.context: BrowserContext | None = None
        self.page: Page | None = None
        self.t0 = time.monotonic()
        self._shot_n = 0
        self.mouse = (0, 0)
        self._target_host = (urlsplit(scope.origin).hostname or "").lower()
        self._target_port = origin_port(scope.origin)
        self._host_cache: dict[tuple[str, int | None], bool] = {}
        self.allowlist: list[str] = []
        self._allowlist_applies: bool | None = None  # decided at the first request (see _internal_target)
        # cdp=True: a dedicated Chromium whose default context IS this job's context, exposed on a
        # loopback DevTools endpoint so a vendor SDK (e.g. Nova Act) can drive it. The SDK attaches to
        # the default context, so our scope routing, headers and recorders apply to everything it does.
        self.cdp = cdp
        self.cdp_endpoint: str | None = None
        self.ua_token = ua_token  # a vendor's own identifying token, kept next to ours
        self._profile_dir: str | None = None
        # Requests dropped from the network log because a cap was hit (checks can't see those).
        self.network_dropped = 0
        self._n_priority = 0
        self._n_other = 0
        self._extra_pages: list[Page] = []  # CDP mode: pages not opened by the site, never followed implicitly
        self._unresponsive_until = 0.0
        self._dialog_notes: list[str] = []
        self._issue_keys: set[tuple[str, str]] = set()
        self.log: Any = None  # the job's EventLog, attached by AgentContext; events before that are buffered
        self._pending_events: list[tuple[str, dict[str, Any]]] = []
        self._webrtc_binding = "__axl_rtc_" + secrets.token_hex(6)
        self._unrouted_binding = "__axl_nr_" + secrets.token_hex(6)
        self._unrouted_told: set[tuple[str, str]] = set()
        self._unrouted_ids: set[str] = set()
        self._closing = False
        # Opt-in unredacted recordings ({"video", "trace", "har"}); the caller has checked allow_recordings.
        self.record: frozenset[str] = frozenset(recording_kinds(record))
        self.recordings: list[str] = []  # file names in evidence_dir, set by close()
        self.recording_notes: list[str] = []  # for the job log (not saved, over the size cap, ...)
        self._tracing = False
        self._recording = False  # recording options were applied to a context; close() must finalise them

    def t(self) -> float:
        return round(time.monotonic() - self.t0, 3)

    # ------------------------------------------------------------------ event log hook

    def attach_log(self, log_: Any) -> None:
        self.log = log_
        pending, self._pending_events = self._pending_events, []
        for kind, kw in pending:
            log_.add(kind, **kw)

    def _event(self, kind: str, **kw: Any) -> None:
        if self.log is not None:
            self.log.add(kind, **kw)
        elif len(self._pending_events) < 100:
            self._pending_events.append((kind, kw))

    def _issue(self, url: str, kind: str, severity: str, detail: str, fix: str, key: str | None = None) -> None:
        k = (kind, key or url)
        if k in self._issue_keys or len(self.ev.page_issues) >= 200:
            return
        self._issue_keys.add(k)
        self.ev.page_issues.append(PageIssue(url=well_formed(redact(url.split("?")[0]))[:500], kind=kind,
                                             severity=severity, detail=well_formed(detail), fix=fix))  # type: ignore[arg-type]

    # ------------------------------------------------------------------ start / CDP

    async def start(self, storage_state: str | None = None) -> Page:
        browser = await self.pool.browser()
        headers: dict[str, str] = {}
        ua = self.pool.default_ua or ""
        if self.ua_token:
            ua = f"{ua} {self.ua_token}".strip()
        if self.identify:
            headers[RUN_HEADER] = self.run_tag
            ua = f"{ua} {user_agent_suffix()}".strip()
        kwargs: dict[str, Any] = dict(
            viewport={"width": self.viewport[0], "height": self.viewport[1]},
            device_scale_factor=1,
            extra_http_headers=headers,
            accept_downloads=False,
            java_script_enabled=True,
            service_workers="block",
            locale="en-US",
            timezone_id="UTC",
        )
        if ua:
            kwargs["user_agent"] = ua
        kwargs.update(self._recording_options())
        if self.cdp:
            self.context = await self._launch_cdp(kwargs)
        else:
            if storage_state:
                kwargs["storage_state"] = storage_state
            self.context = await browser.new_context(**kwargs)
        self.context.set_default_timeout(15_000)
        if "trace" in self.record:
            try:
                await self.context.tracing.start(screenshots=True, snapshots=True, title=self.run_tag)
                self._tracing = True
            except Exception as e:  # noqa: BLE001 - the job runs on without a trace
                self.recording_notes.append(f"trace not recorded: tracing could not start ({type(e).__name__})")
        await self.context.route("**/*", self._route)
        await self.context.route_web_socket(re.compile(".*"), self._route_ws)
        await self.context.expose_binding(self._webrtc_binding, self._on_webrtc)
        await self.context.add_init_script(f"({WEBRTC_OFF_JS})({json.dumps(self._webrtc_binding)})")
        await self.context.expose_binding(self._unrouted_binding, self._on_unrouted)
        await self.context.add_init_script(
            f"({UNROUTED_OFF_JS})({json.dumps([self._unrouted_binding, bool(self.scope.read_only)])})")
        if self.cdp and storage_state:
            await self._load_state(storage_state)
        self.page = self.context.pages[0] if self.cdp and self.context.pages else await self.context.new_page()
        # One tab per job. Site popups are followed in the main tab, then closed (in CDP mode too); pages a
        # vendor SDK opens itself are recorded but only become the session page when the SDK says it drives them.
        self.context.on("page", self._on_cdp_page if self.cdp else self._on_popup)
        self._wire(self.page)
        return self.page

    def _recording_options(self) -> dict[str, Any]:
        """Context options for video and HAR (the same for a pool context and a CDP persistent context).
        Both are finalised when the context closes; the trace is started and saved separately."""
        opts: dict[str, Any] = {}
        if not self.record:
            return opts
        self.evidence_dir.mkdir(parents=True, exist_ok=True)
        clear_recordings(self.evidence_dir)
        self._recording = True
        if "video" in self.record:
            vdir = self.evidence_dir / _VIDEO_TMP
            vdir.mkdir(exist_ok=True)
            opts["record_video_dir"] = str(vdir)
            opts["record_video_size"] = {"width": self.viewport[0], "height": self.viewport[1]}
        if "har" in self.record:
            opts["record_har_path"] = str(self.evidence_dir / RECORDING_FILES["har"])
        return opts

    async def _launch_cdp(self, kwargs: dict[str, Any]) -> BrowserContext:
        if not cdp_agents_allowed():
            raise RuntimeError("CDP agents are disabled: they expose a local DevTools port while they run. "
                               "Set allow_cdp_agents: true in axl.yaml on a single-tenant worker host to enable them.")
        assert self.pool._pw is not None
        self._profile_dir = private_tmpdir("axl-cdp-")
        args = ["--disable-dev-shm-usage", "--no-first-run", "--disable-extensions", *WEBRTC_ARGS,
                "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0"]
        ctx = await self.pool._pw.chromium.launch_persistent_context(
            self._profile_dir, headless=True, args=args, chromium_sandbox=self.pool.sandboxed and
            get_config().browser_sandbox, **kwargs)
        try:
            port_file = Path(self._profile_dir) / "DevToolsActivePort"
            lines: list[str] = []
            for _ in range(100):
                if port_file.exists():
                    lines = port_file.read_text(encoding="utf-8").splitlines()
                    if len(lines) >= 2:
                        break
                await asyncio.sleep(0.05)
            if len(lines) < 2:
                raise RuntimeError("Chromium did not report its DevTools port within 5s "
                                   "(no DevToolsActivePort file); the CDP session could not start")
            port, path = lines[:2]
            self.cdp_endpoint = f"ws://127.0.0.1:{int(port)}{path}"
        except BaseException:
            # Never leak the launched Chromium (it has a DevTools port open) when discovery fails.
            try:
                await asyncio.wait_for(ctx.close(), CLOSE_TIMEOUT_S)
            except BaseException:  # noqa: BLE001
                pass
            _kill_profile_processes(self._profile_dir)
            shutil.rmtree(self._profile_dir, ignore_errors=True)
            self._profile_dir = None
            self.cdp_endpoint = None
            raise
        return ctx

    async def _load_state(self, storage_state: str) -> None:
        """Persistent contexts can't take storage_state; load its cookies and localStorage by hand."""
        assert self.context
        data = json.loads(Path(storage_state).read_text(encoding="utf-8"))
        if data.get("cookies"):
            await self.context.add_cookies(data["cookies"])
        mark = "__axl_state_" + secrets.token_hex(4)
        for origin in data.get("origins") or []:
            items = {i["name"]: i["value"] for i in origin.get("localStorage") or []}
            if items:
                # Applied once per origin and tab (a sessionStorage marker), as a normal context's storage_state
                # is: later changes the site makes (token refresh, cart) must survive the next navigation.
                await self.context.add_init_script(
                    "(([o, items, mark]) => { if (location.origin !== o) return; try {"
                    " if (sessionStorage.getItem(mark)) return;"
                    " for (const [k, v] of Object.entries(items)) localStorage.setItem(k, v);"
                    " sessionStorage.setItem(mark, '1'); } catch (e) {} })("
                    + json.dumps([origin.get("origin"), items, mark]) + ")")

    async def _on_cdp_page(self, page: Page) -> None:
        """CDP mode: a page appeared in the job's context (a site popup, or a tab the SDK opened). It is recorded
        and watched, but never silently becomes the session page: only a page the agent reports driving does
        (follow_agent_url). The SDK drives its own page, so closing or redirecting it under the SDK is not an
        option; a few extra pages are kept open and older ones closed."""
        try:
            opener = await page.opener()
        except Exception:  # noqa: BLE001
            opener = None
        self._wire(page)
        self._extra_pages = [p for p in self._extra_pages if not p.is_closed()]
        self._extra_pages.append(page)
        why = "the page opened a new window" if opener is not None else "a new tab was opened in the browser (not by the page)"
        if opener is None and page.url in ("", "about:blank"):
            # An SDK's own blank working tab (browser-use opens one): note it only once it loads something.
            def _first_load(frame: Any, page: Page = page) -> None:
                if frame == page.main_frame and frame.url not in ("", "about:blank"):
                    page.remove_listener("framenavigated", _first_load)
                    self._note_popup(frame.url, why)

            page.on("framenavigated", _first_load)
        else:
            self._note_popup(page.url, why)
        if len(self._extra_pages) > MAX_EXTRA_PAGES:
            old = self._extra_pages.pop(0)
            try:
                await old.close()
            except Exception:  # noqa: BLE001
                pass

    def follow_agent_url(self, url: str) -> None:
        """CDP mode: the SDK reports the URL it is on. If that is another page we watch (and not ours), it moved
        to that page: make it the session page, so final evidence describes where the agent finished."""
        if not self.cdp or not url or self.page is None or self.page.url == url:
            return
        cands = [p for p in self._extra_pages if not p.is_closed() and p.url == url]
        if len(cands) == 1 and cands[0] is not self.page:
            old = self.page
            self.page = cands[0]
            self._extra_pages = [p for p in self._extra_pages if p is not cands[0]]
            if not old.is_closed():
                self._extra_pages.append(old)

    def _note_popup(self, url: str, why: str) -> None:
        if len(self.ev.popups) < 100:
            self.ev.popups.append(redact(url)[:500])
        self._event("note", action="popup", url=url, text=f"{why}: {url}")

    def _wire(self, page: Page) -> None:
        page.on("request", self._on_request)
        page.on("response", self._on_response)
        page.on("dialog", self._on_dialog)
        page.on("framenavigated", self._on_nav)

    async def _on_popup(self, page: Page) -> None:
        # Keep a single tab: popups are followed in the main page if in scope, then closed.
        url = page.url
        try:
            await page.close()
        except Exception:  # noqa: BLE001
            pass
        if url and url != "about:blank" and self.scope.allows_url(url) and self.page:
            try:
                await self.page.goto(url)
            except Exception:  # noqa: BLE001 - the page keeps whatever it shows; the agent carries on
                pass

    # ------------------------------------------------------------------ dialogs

    async def _on_dialog(self, dialog: Any) -> None:
        """Native dialogs: alert is closed, beforeunload ("Leave site?") accepted so navigation isn't blocked,
        confirm and prompt dismissed (Cancel), as the Anthropic toolsets' reference driver does. Every dialog is
        recorded and reported to the agent with its next result, so a Cancel is never silent."""
        kind = str(getattr(dialog, "type", "") or "dialog")
        try:
            message = well_formed(redact(str(dialog.message or "")))
        except Exception:  # noqa: BLE001
            message = ""
        accept = kind in ("beforeunload", "alert")
        try:
            await (dialog.accept() if accept else dialog.dismiss())
        except Exception:  # noqa: BLE001 - already handled (another CDP client) or the page is gone
            pass
        action = {"alert": "closed", "beforeunload": "accepted (navigation continued)"}.get(kind, "dismissed")
        url = ""
        try:
            url = dialog.page.url if getattr(dialog, "page", None) else (self.page.url if self.page else "")
        except Exception:  # noqa: BLE001
            pass
        if len(self.ev.dialogs) < 50:
            self.ev.dialogs.append({"t": self.t(), "type": kind, "message": message[:300], "action": action,
                                    "url": redact(url)[:500]})
        self._event("note", action="dialog", url=url or None, text=f'{kind} dialog "{message[:300]}" {action}',
                    detail={"type": kind, "result": action})
        shown = message if len(message) <= 200 else message[:200] + "…"
        quoted = f" {json.dumps(' '.join(shown.split()), ensure_ascii=False)}" if shown else ""
        article = "An" if kind[:1].lower() in "aeiou" else "A"
        if kind == "beforeunload":
            line = f"The page asked to confirm leaving it{quoted}; the browser left the page."
        else:
            line = f"{article} {kind} dialog{quoted} was {'dismissed' if kind != 'alert' else 'closed'}."
        if len(self._dialog_notes) < 4:
            self._dialog_notes.append(line)
        if kind in ("alert", "confirm", "prompt") and url:
            self._issue(url, "native_dialog", "medium",
                        f'The page opened a native {kind}() dialog ("{message[:120]}"). Native dialogs block the page '
                        "until answered, and many agents can't see or answer them. AX Launchpad "
                        f"{'closed' if kind == 'alert' else 'dismissed (cancelled)'} it.",
                        "Use an in-page confirmation step (a review screen or an HTML dialog) instead of "
                        "window.alert/confirm/prompt.", key=f"{kind}:{urlsplit(url).path}")

    def take_dialog_notes(self) -> list[str]:
        """Lines for the agent's next tool result about dialogs since the last call (at most a few)."""
        notes, self._dialog_notes = self._dialog_notes, []
        return notes

    # ------------------------------------------------------------------ scope routing

    def _block(self, method: str, url: str, resource_type: str, reason: str = "scope") -> None:
        if len(self.ev.blocked) < 500:
            self.ev.blocked.append(NetworkEntry(t=self.t(), method=method, url=well_formed(redact(url))[:500],
                                                resource_type=resource_type, reason=reason))

    async def _internal_target(self) -> bool:
        """Whether this job's target is itself an allowlisted internal host. Only then does the allowlist let
        the browser reach other internal hosts (an internal CDN, say): the allowlist authorises testing those
        hosts, not letting a public site's pages (verified, attested or read-only) reach into the network."""
        if self._allowlist_applies is None:
            t = self._target_host
            self._allowlist_applies = bool(self.allowlist) and origin_allowlisted(self.scope.origin, self.allowlist) \
                and (is_loopback_host(t) or await asyncio.to_thread(is_private_host, t))
        return self._allowlist_applies

    async def _host_is_public(self, host: str, port: int | None) -> bool:
        """Cross-origin hosts must resolve only to public addresses. Exceptions: the target's own host:port
        (e.g. its assets outside the allowed paths, on an internal target), and, from an allowlisted internal
        target's pages only, other hosts the admin allowlisted."""
        host = host.lower()
        if host == self._target_host and port == self._target_port:
            return True
        key = (host, port)
        if key in self._host_cache:
            return self._host_cache[key]
        ok = (await self._internal_target() and host_allowlisted(host, self.allowlist, port)) \
            or not await asyncio.to_thread(is_private_host, host)
        self._host_cache[key] = ok
        return ok

    async def _request_allowed(self, url: str, method: str, is_doc: bool) -> bool:
        return await self._refusal(url, method, is_doc) is None

    async def _refusal(self, url: str, method: str, is_doc: bool) -> str | None:
        """None if the request may go out, else why not: "read_only", "robots" or "scope" (see NetworkEntry)."""
        scheme = url.split(":", 1)[0].lower()
        if scheme in ("data", "blob", "about"):
            return None
        if scheme not in ("http", "https"):
            return "scope"
        if self.scope.read_only and method.upper() not in ("GET", "HEAD"):
            return "read_only"  # read-only scope (e.g. an unverified site): nothing that could change state, anywhere
        if self.scope.robots_disallows(url):
            return "robots"  # a site nobody authorised: no request robots.txt disallows, page load or not
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        try:
            port = parts.port or (443 if scheme == "https" else 80)
        except ValueError:
            return "scope"
        if self.scope.allows_url(url):
            # Scope may cover subdomains; a subdomain must not point at a private address.
            ok = host == self._target_host or await self._host_is_public(host, port)
            return None if ok else "scope"
        if is_doc or method not in ("GET", "HEAD"):
            return "scope"  # no navigation or state-changing request outside the verified site
        # Third-party GET subresources (CDNs) only to public hosts.
        return None if await self._host_is_public(host, port) else "scope"

    @staticmethod
    def _is_main_frame(request: Request) -> bool:
        try:
            return request.frame.parent_frame is None
        except Exception:  # noqa: BLE001 - e.g. service-worker requests have no frame: treat as top level
            return True

    def _doc_kind(self, request: Request) -> str:
        """'document' for top-level navigations (they count against staying in scope), 'subframe' for
        documents loaded into iframes (the site's own embeds: chat, maps, payment fields)."""
        return "document" if self._is_main_frame(request) else "subframe"

    def _blocked_frame(self, url: str) -> None:
        page_url = self.page.url if self.page else self.scope.origin
        host = (urlsplit(url).hostname or "").lower()
        self._issue(page_url, "frame_outside_test_scope", "low",
                    f"An embedded frame from {host} was blocked because it is outside the test scope; "
                    "agents in this run did not see its content.",
                    "If agents need this frame (e.g. hosted payment fields or a chat widget), add its host to the "
                    "target's scope.", key=f"frame:{host}")

    async def _route(self, route: Route, request: Request) -> None:
        url = request.url
        is_doc = request.resource_type == "document"
        if url.split(":", 1)[0].lower() in ("data", "blob", "about"):
            await route.continue_()
            return
        if why := await self._refusal(url, request.method, is_doc):
            kind = self._doc_kind(request) if is_doc else request.resource_type
            self._block(request.method, url, kind, why)
            if kind == "subframe":
                self._blocked_frame(url)
            await route.abort("blockedbyclient")
            return
        # Fetch ourselves without following redirects, so every hop is checked against the same rules.
        try:
            resp = await route.fetch(max_redirects=0, timeout=30_000)
        except Exception:  # noqa: BLE001 - network error: let the page see a failed request
            await route.abort("failed")
            return
        if 300 <= resp.status < 400:
            loc = resp.headers.get("location")
            if loc:
                nxt = urljoin(url, loc)
                if why := await self._refusal(nxt, "GET", is_doc):
                    kind = self._doc_kind(request) if is_doc else request.resource_type
                    self._block("GET", nxt, kind, why)
                    if kind == "subframe":
                        self._blocked_frame(nxt)
                    await route.fulfill(status=403, content_type="text/plain",
                                        body="Blocked by AX Launchpad: redirect outside the test scope.")
                    return
        await route.fulfill(response=resp)

    async def _route_ws(self, ws: Any) -> None:
        url = ws.url
        http_url = "http" + url[2:] if url.startswith("ws") else url
        if (not self.scope.read_only and self.scope.allows_url(http_url)
                and (urlsplit(http_url).hostname or "").lower() == self._target_host):
            ws.connect_to_server()
            return
        self._block("GET", url, "websocket", "read_only" if self.scope.read_only else "scope")
        # A read-only scope allows no WebSockets at all: messages can change state and the router can't see them.
        await ws.close(code=1008, reason="read-only test scope" if self.scope.read_only else "outside test scope")

    def _on_webrtc(self, source: Any, name: Any = "") -> None:
        try:
            url = source["frame"].url
        except Exception:  # noqa: BLE001
            url = self.page.url if self.page else ""
        entry = f"webrtc:{redact(url)[:400]}"
        if not any(b.resource_type == "webrtc" and b.url == entry for b in self.ev.blocked):
            self._block("CONNECT", entry, "webrtc", "disabled")
            self._event("blocked", action="webrtc", url=url,
                        text="The page tried to use WebRTC, which is disabled in the test browser "
                             "(its connections would bypass the test scope).")

    def _on_unrouted(self, source: Any, kind: Any = "", url: Any = "", method: Any = "", why: Any = "",
                     rid: Any = "") -> None:
        """UNROUTED_OFF_JS refused a request the router would never have seen (or a page used an API it removed)."""
        kind, why, method, rid = str(kind), str(why), (str(method).upper()[:10] or "GET"), str(rid)[:40]
        if self._closing or kind not in UNROUTED_KINDS:
            return  # the job's own close unloads the page: whatever it tries then was refused, and isn't evidence
        if rid in self._unrouted_ids or len(self._unrouted_ids) > 5000:
            return
        self._unrouted_ids.add(rid)
        try:
            frame_url = source["frame"].url
        except Exception:  # noqa: BLE001
            frame_url = self.page.url if self.page else ""
        if kind in ("sharedworker", "fetchlater"):
            entry = f"{kind}:{redact(frame_url)[:400]}"
            if any(b.resource_type == kind and b.url == entry for b in self.ev.blocked):
                return
            self._block("GET", entry, kind, "disabled")
            text = UNROUTED_TEXT[kind]
        else:
            self._block(method, str(url) or frame_url, kind, "leaving" if why == "leaving" else "read_only")
            text = UNROUTED_TEXT["leaving" if why == "leaving" else "read-only"].format(
                what=UNROUTED_WHAT.get(kind, "request"), method=method)
        if (kind, why) not in self._unrouted_told:  # every attempt is in the blocked list; the log says it once
            self._unrouted_told.add((kind, why))
            self._event("blocked", action=kind, url=str(url) or frame_url, text=text)

    # ------------------------------------------------------------------ recorders

    def _on_request(self, request: Request) -> None:
        rt = request.resource_type
        if rt in ("image", "font", "stylesheet", "media"):
            return
        # Safety checks read state-changing requests and top-level documents: never let busy pages push them out.
        priority = request.method not in ("GET", "HEAD") or (rt == "document" and self._is_main_frame(request))
        if priority:
            if self._n_priority >= MAX_NETWORK_PRIORITY:
                self.network_dropped += 1
                return
            self._n_priority += 1
        else:
            if self._n_other >= MAX_NETWORK:
                self.network_dropped += 1
                return
            self._n_other += 1
        self.ev.network.append(NetworkEntry(t=self.t(), method=request.method,
                                            url=well_formed(redact(request.url))[:500], resource_type=rt))

    async def _on_response(self, response: Any) -> None:
        req = response.request
        try:
            is_main_doc = req.resource_type == "document" and req.frame.parent_frame is None
        except Exception:  # noqa: BLE001 - e.g. service-worker requests have no frame
            is_main_doc = False
        if is_main_doc:
            self.ev.documents.append(NetworkEntry(t=self.t(), method=req.method,
                                                  url=well_formed(redact(response.url))[:500],
                                                  status=response.status, resource_type="document"))
            if response.status in (403, 429, 503):
                self.ev.challenge_seen = True
        clean = well_formed(redact(req.url))[:500]
        for e in reversed(self.ev.network[-50:]):
            if e.url == clean and e.status is None and e.method == req.method:
                e.status = response.status
                break

    def _on_nav(self, frame: Any) -> None:
        try:
            top = frame.parent_frame is None
            pg = frame.page
        except Exception:  # noqa: BLE001
            top, pg = False, None
        if top and pg is not self.page:
            url = redact(frame.url)[:500]
            if pg in self._extra_pages and url and url != "about:blank" and url not in self.ev.popups \
                    and len(self.ev.popups) < 100:
                self.ev.popups.append(url)  # where a popup went
            return
        if top:
            url = frame.url
            if url and (not self.ev.visited or self.ev.visited[-1] != url) and len(self.ev.visited) < 2000:
                self.ev.visited.append(url)

    # ------------------------------------------------------------------ bounded page access

    def unresponsive(self) -> bool:
        return time.monotonic() < self._unresponsive_until

    def _mark_unresponsive(self, what: str) -> None:
        self._unresponsive_until = time.monotonic() + UNRESPONSIVE_BACKOFF_S
        first = not self.ev.unresponsive
        self.ev.unresponsive = True
        if first:
            url = self.page.url if self.page else self.scope.origin
            self._event("error", action="page_unresponsive", url=url,
                        text=f"The page did not respond within {EVIDENCE_TIMEOUT_S:.0f}s ({what}); "
                             "a script is probably keeping the browser busy.")
            self._issue(url, "page_unresponsive", "high",
                        "The page stopped responding: a script kept the browser busy, so neither agents nor "
                        "assistive technology could use it, and some evidence could not be captured.",
                        "Profile the page's JavaScript for long-running loops or very large DOM work.",
                        key="unresponsive")

    async def bounded(self, aw: Any, what: str, timeout: float = EVIDENCE_TIMEOUT_S) -> Any:
        """Await a page operation with a timeout. A timeout marks the page unresponsive (further captures fail
        fast for a while) and raises PageUnresponsive; other errors propagate."""
        if self.unresponsive():
            if asyncio.iscoroutine(aw):
                aw.close()
            raise PageUnresponsive(f"the page is not responding ({what} skipped)")
        try:
            return await asyncio.wait_for(aw, timeout)
        except TimeoutError:
            self._mark_unresponsive(what)
            raise PageUnresponsive(f"the page did not respond within {timeout:.0f}s ({what})") from None

    async def evaluate(self, js: str, arg: Any = None, what: str = "script", timeout: float = EVIDENCE_TIMEOUT_S) -> Any:
        assert self.page
        return await self.bounded(self.page.evaluate(js, arg), what, timeout)

    async def title(self) -> str:
        if not self.page:
            return ""
        try:
            return well_formed(await self.bounded(self.page.title(), "title", 5.0))
        except Exception:  # noqa: BLE001
            return ""

    # ------------------------------------------------------------------ helpers for agents

    def absolute(self, url_or_path: str) -> str:
        return urljoin(self.scope.origin + "/", url_or_path)

    async def goto(self, url_or_path: str) -> tuple[bool, str]:
        assert self.page
        url = self.absolute(url_or_path.strip())
        if not self.scope.allows_url(url):
            self._block("GET", url, "navigation")
            return False, f"Navigation to {url} is outside the test scope and was blocked."
        try:
            resp = await self.page.goto(url, wait_until="domcontentloaded", timeout=20_000)
            await self.settle()
            status = resp.status if resp else None
            return True, f"Loaded {self.page.url} (HTTP {status})"
        except Exception as e:  # noqa: BLE001
            return False, f"Navigation failed: {_nav_reason(e)}"

    async def settle(self, ms: int = 4000) -> None:
        if not self.page:
            return
        try:
            await asyncio.wait_for(self.page.wait_for_load_state("networkidle", timeout=ms), ms / 1000 + 2)
        except Exception:  # noqa: BLE001
            pass

    async def screenshot(self, label: str = "") -> tuple[bytes, str]:
        assert self.page
        self._shot_n += 1
        name = f"shot_{self._shot_n:03d}.png"
        try:
            png = await self.bounded(self.page.screenshot(type="png", full_page=False, timeout=10_000),
                                     "screenshot", 12.0)
        except PageUnresponsive:
            raise
        except Exception as e:  # noqa: BLE001
            if "Timeout" in type(e).__name__:
                self._mark_unresponsive("screenshot")
                raise PageUnresponsive("the page did not respond in time (screenshot)") from None
            await asyncio.sleep(0.5)
            png = await self.bounded(self.page.screenshot(type="png", full_page=False, timeout=10_000),
                                     "screenshot", 12.0)
        (self.evidence_dir / name).write_bytes(png)
        return png, name

    async def page_text(self, limit: int = 6000) -> str:
        if not self.page:
            return ""
        try:
            text = await self.evaluate("(n) => {" + JS_TEXT + " return cut(document.body ? document.body.innerText : '', n); }",
                                       int(limit), "page text")
        except Exception:  # noqa: BLE001
            return ""
        return well_formed(text or "")[:limit]

    async def elements(self, max_items: int = 120) -> list[dict]:
        assert self.page
        try:
            items = await self.evaluate(ELEMENTS_JS, max_items, "element list")
        except Exception:  # noqa: BLE001
            return []
        return [{k: (well_formed(v) if isinstance(v, str) else v) for k, v in it.items()} for it in items or []]

    async def audit_current(self) -> None:
        """Audit the current page once per distinct path (max 20 per job)."""
        if not self.page:
            return
        url = self.page.url
        parts = urlsplit(url)
        key = parts.path or "/"
        if key in self.ev.audited_urls or len(self.ev.audited_urls) >= 20 or not self.scope.allows_url(url):
            return
        self.ev.audited_urls.add(key)
        try:
            res = await self.evaluate(AUDIT_JS, None, "page audit")
        except Exception:  # noqa: BLE001
            return
        clean_url = well_formed(redact(url.split("?")[0]))
        for it in res.get("issues", []):
            self.ev.page_issues.append(PageIssue(url=clean_url, **{
                k: (well_formed(it.get(k)) if isinstance(it.get(k), str) else it.get(k))
                for k in ("kind", "severity", "detail", "selector", "wcag", "fix")}))
        sample = res.get("text_sample", "")
        if any(m in sample for m in CHALLENGE_MARKERS):
            self.ev.challenge_seen = True
            self.ev.page_issues.append(PageIssue(
                url=clean_url, kind="bot_challenge", severity="high",
                detail="The page shows the agent a check it can't pass, or an access-denied message.",
                fix="Decide how verified, customer-authorised agents should be treated on this page; signed agent "
                    "identity (e.g. Web Bot Auth) lets you recognise them.",
            ))

    async def save_final(self) -> dict[str, str]:
        files: dict[str, str] = {}
        if not self.page:
            return files
        try:
            # Cut inside the page: a 40 MB DOM must not be pulled into the worker before slicing.
            html = await self.evaluate(
                "(n) => {" + JS_TEXT + " const d = document.doctype ? '<!DOCTYPE ' + document.doctype.name + '>\\n' : '';"
                " return cut(d + (document.documentElement ? document.documentElement.outerHTML : ''), n); }",
                2_000_000, "final DOM")
            (self.evidence_dir / "final_dom.html").write_text(well_formed(redact(html or "")), encoding="utf-8")
            files["dom"] = "final_dom.html"
        except Exception:  # noqa: BLE001
            pass
        try:
            # The accessibility tree of a huge DOM is huge too (and arrives whole): skip it past a size.
            n = await self.evaluate("() => document.getElementsByTagName('*').length", None, "element count", 5.0)
            if int(n or 0) > MAX_ARIA_ELEMENTS:
                raise PageUnresponsive(f"{n} elements: accessibility tree not captured")
            snap = await self.bounded(self.page.locator("body").aria_snapshot(timeout=5000), "accessibility tree", 8.0)
            (self.evidence_dir / "final_aria.yaml").write_text(well_formed(redact(snap[:500_000])), encoding="utf-8")
            files["aria"] = "final_aria.yaml"
        except Exception:  # noqa: BLE001
            pass
        return files

    async def close(self) -> None:
        """Close the job's browser context. Never hangs: a context that doesn't close in time is abandoned (and a
        CDP session's own Chromium is killed). Recordings are finalised here, within the same time budget: the
        trace is saved first (bounded), then closing the context writes the video and the HAR."""
        ctx = self.context
        final_page = self.page
        self._closing = True
        self.context = None
        self.page = None
        self.cdp_endpoint = None
        self._extra_pages = []
        video_src: Path | None = None
        closed = ctx is None
        try:
            if ctx:
                deadline = time.monotonic() + CLOSE_TIMEOUT_S
                if "video" in self.record and final_page is not None:
                    video_src = await self._video_file(final_page)
                if self._tracing:
                    self._tracing = False
                    await self._save_trace(ctx, min(TRACE_STOP_TIMEOUT_S, CLOSE_TIMEOUT_S / 2))
                try:
                    await asyncio.wait_for(ctx.close(), max(CLOSE_TIMEOUT_S / 2, deadline - time.monotonic()))
                    closed = True
                except Exception:  # noqa: BLE001 - incl. TimeoutError: a wedged renderer
                    log.warning("browser context did not close within %ss", CLOSE_TIMEOUT_S)
                    if not self._profile_dir:
                        for p in list(getattr(ctx, "pages", []) or []):
                            try:
                                await asyncio.wait_for(p.close(run_before_unload=False), 5)
                            except Exception:  # noqa: BLE001
                                pass
        finally:
            # Also when the caller's own time limit cancels this close: never leak a CDP Chromium (it has a
            # DevTools port open), and never offer a half-written recording.
            if self._profile_dir:
                _kill_profile_processes(self._profile_dir)
                shutil.rmtree(self._profile_dir, ignore_errors=True)
                self._profile_dir = None
            if self._recording:
                self._recording = False
                self._finish_recordings(video_src, closed)

    async def _video_file(self, page: Page) -> Path | None:
        """Where Playwright writes `page`'s video (complete once the context has closed)."""
        try:
            video = page.video
            return Path(await asyncio.wait_for(video.path(), 5)) if video else None
        except Exception:  # noqa: BLE001 - e.g. the page produced no video
            return None

    async def _save_trace(self, ctx: BrowserContext, timeout: float) -> None:
        path = self.evidence_dir / RECORDING_FILES["trace"]
        try:
            await asyncio.wait_for(ctx.tracing.stop(path=str(path)), timeout)
        except Exception as e:  # noqa: BLE001 - incl. TimeoutError: the page kept the browser busy
            why = (f"saving it took longer than {timeout:g}s (the page kept the browser busy)"
                   if isinstance(e, TimeoutError) else type(e).__name__)
            self.recording_notes.append(f"trace not saved: {why}")
            with contextlib.suppress(OSError):
                path.unlink()

    def _finish_recordings(self, video_src: Path | None, closed: bool) -> None:
        """Keep the session page's video as video.webm, drop the rest, and list what was saved."""
        ev = self.evidence_dir
        late = "" if closed else " (the browser did not close in time)"
        try:
            if "video" in self.record:
                dst = ev / RECORDING_FILES["video"]
                if video_src is not None and video_src.is_file() and video_src.stat().st_size > 0:
                    shutil.move(str(video_src), str(dst))
                    if not closed:
                        self.recording_notes.append(f"video may be cut short{late}")
                else:
                    self.recording_notes.append(f"video not saved: no video was written{late}")
            if "har" in self.record and not (ev / RECORDING_FILES["har"]).is_file():
                self.recording_notes.append(f"HAR not saved: it is written when the browser closes{late}")
        except OSError as e:
            self.recording_notes.append(f"recordings could not be finalised ({type(e).__name__})")
        finally:
            shutil.rmtree(ev / _VIDEO_TMP, ignore_errors=True)
        self.recordings = collect_recordings(ev, self.recording_notes)

    def write_json(self, name: str, data: Any) -> str:
        text = json.dumps(data, indent=1, default=str, ensure_ascii=False)
        (self.evidence_dir / name).write_text(text, encoding="utf-8", errors="replace")
        return name


# ------------------------------------------------------------------ low-level input helpers

KEY_MAP = {
    "return": "Enter", "enter": "Enter", "kp_enter": "Enter", "tab": "Tab", "escape": "Escape", "esc": "Escape",
    "backspace": "Backspace", "delete": "Delete", "space": "Space", "up": "ArrowUp", "down": "ArrowDown",
    "left": "ArrowLeft", "right": "ArrowRight", "page_up": "PageUp", "pageup": "PageUp", "page_down": "PageDown",
    "pagedown": "PageDown", "home": "Home", "end": "End", "ctrl": "Control", "control": "Control", "alt": "Alt",
    "shift": "Shift", "super": "Meta", "cmd": "Meta", "meta": "Meta", "win": "Meta", "arrowup": "ArrowUp",
    "arrowdown": "ArrowDown", "arrowleft": "ArrowLeft", "arrowright": "ArrowRight",
}


def to_playwright_key(combo: str) -> str:
    parts = [p for p in combo.replace(" ", "").split("+") if p]
    out = []
    for p in parts:
        mapped = KEY_MAP.get(p.lower())
        if mapped:
            out.append(mapped)
        elif len(p) == 1:
            out.append(p)
        elif p.lower().startswith("f") and p[1:].isdigit():
            out.append(p.upper())
        else:
            out.append(p[0].upper() + p[1:])
    return "+".join(out)


def _nav_reason(e: Exception) -> str:
    """Name the network error (net::ERR_NAME_NOT_RESOLVED, timeout, ...) without echoing page content."""
    import re as _re

    m = _re.search(r"net::ERR_[A-Z_]+", str(e))
    if m:
        hint = {"net::ERR_NAME_NOT_RESOLVED": "the host name doesn't resolve",
                "net::ERR_CONNECTION_REFUSED": "nothing is listening at that address",
                "net::ERR_CERT_AUTHORITY_INVALID": "the TLS certificate isn't trusted",
                "net::ERR_CERT_COMMON_NAME_INVALID": "the TLS certificate doesn't match the host"}.get(m.group(0))
        return m.group(0) + (f" ({hint})" if hint else "")
    if "Timeout" in type(e).__name__ or "Timeout" in str(e)[:200]:
        return "timed out after 20s"
    return type(e).__name__
