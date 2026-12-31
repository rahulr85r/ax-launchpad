# SPDX-FileCopyrightText: 2026 Rahul R
# SPDX-License-Identifier: Apache-2.0

"""Which sites a run may test, and how much it may do there (see docs/PROTECTIONS.md).

A target is authorised by ONE of:
  * DNS:    ``_ax-launchpad.<host>  TXT  "axl-verify=<token>"`` (covers the host and its subdomains)
  * File:   ``<origin>/.well-known/ax-launchpad.json`` containing ``{"verify": "<token>"}``
  * Header: every response (or at least ``GET /``) carries ``AX-Launchpad-Verify: <token>``; whoever runs
            the site's edge (CDN, WAF, load balancer) or the app can add it, no DNS or web team needed
  * Allowlist (internal hosts only) or attestation (an admin records who authorised the test and why;
    expires, audited, printed on every report; off in strict mode, require_ownership_proof)
Exempt: localhost / loopback. Unauthorised public sites can only be tested read-only: GET/HEAD requests
only (no POST form submits, beacons or WebSockets), no sign-in, robots.txt respected on every request,
traffic always labelled.
The well-known file can also declare scope: allowed_paths, max_concurrency, test_windows.

This guards against testing the wrong site by mistake and makes authorisation visible; it is not a
barrier against someone who edits the code.
"""

from __future__ import annotations

import fnmatch
import ipaddress
import json
import re
import secrets
import socket
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import httpx

from .db import Target, session, utcnow

VERIFY_TTL = timedelta(days=30)
# Read-only runs on a site that isn't verified re-check its proof at most this often (`axl verify` always does):
# the site never asked for the test, so it shouldn't see a verification fetch with every run.
VERIFY_RECHECK = timedelta(hours=1)
WELL_KNOWN_PATH = "/.well-known/ax-launchpad.json"
DNS_PREFIX = "_ax-launchpad."
MAX_WELL_KNOWN_BYTES = 16 * 1024
VERIFY_HEADER = "AX-Launchpad-Verify"
ATTEST_MAX_DAYS = 90
MAX_ROBOTS_BYTES = 512 * 1024  # RFC 9309: parse at least 500 KiB
ROBOTS_TOKEN = "axlaunchpad"  # noqa: S105 - the product token in our User-Agent (AXLaunchpad/<version>)
LOOPBACK_NAMES = {"localhost", "127.0.0.1", "::1", "[::1]"}


def new_token() -> str:
    """A fresh per-target token, or the organisation token from `verification_token` / AXL_VERIFY_TOKEN.
    The organisation token lets ephemeral CI databases verify the same DNS/well-known record every run.
    Verification guards against testing the wrong site by mistake; it is not a secret (DNS is public)."""
    from .config import get_config

    return get_config().verification_token or "axl-verify-" + secrets.token_hex(12)


def origin_of(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("URL must be http(s) with a host")
    host = parts.hostname.lower()
    port = f":{parts.port}" if parts.port else ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{parts.scheme}://{host}{port}"


def host_of(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def is_loopback_host(host: str) -> bool:
    host = host.strip("[]").lower()
    if host in LOOPBACK_NAMES or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _resolve_ips(host: str) -> list[ipaddress._BaseAddress]:
    try:
        infos = socket.getaddrinfo(host.strip("[]"), None)
    except socket.gaierror:
        return []
    out = []
    for info in infos:
        try:
            out.append(ipaddress.ip_address(info[4][0]))
        except ValueError:
            pass
    return out


_SHARED = ipaddress.ip_network("100.64.0.0/10")     # carrier-grade NAT: Tailscale, cloud metadata (100.100.100.200)
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _non_public(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = ip.ipv4_mapped or (ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF) if ip in _NAT64 else None)
        if embedded is not None and _non_public(embedded):
            return True
    return (ip.is_private or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_loopback
            or ip.is_unspecified or (isinstance(ip, ipaddress.IPv4Address) and ip in _SHARED))


def is_private_host(host: str) -> bool:
    """True when the host is, or resolves to, a private/link-local/reserved/shared (CGNAT) address."""
    host = host.strip("[]")
    try:
        ips = [ipaddress.ip_address(host)]
    except ValueError:
        ips = _resolve_ips(host)
    return any(_non_public(ip) for ip in ips)


def resolves(host: str) -> bool:
    host = host.strip("[]")
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return bool(_resolve_ips(host))


def host_allowlisted(host: str, allowlist: list[str], port: int | None = None) -> bool:
    """Entries: 'host', '*.domain', or 'host:port' (a port-specific entry only matches that port)."""
    host = host.lower().strip("[]")
    for entry in allowlist:
        entry = entry.lower().strip()
        if not entry:
            continue
        e_host, e_port = entry, None
        if entry.count(":") == 1 and entry.rsplit(":", 1)[1].isdigit():
            e_host, e_port = entry.rsplit(":", 1)[0], int(entry.rsplit(":", 1)[1])
            if port is None or port != e_port:
                continue
        if host == e_host or (e_host.startswith("*.") and host.endswith(e_host[1:])):
            return True
    return False


# Shared deployments (axl serve / axl worker) don't trust loopback: anything on the worker host
# (model servers, sidecars, this API) would otherwise be testable without verification.
SERVER_MODE = False


def set_server_mode(on: bool = True) -> None:
    global SERVER_MODE
    SERVER_MODE = on


def origin_port(origin: str) -> int:
    p = urlsplit(origin)
    return p.port or (443 if p.scheme == "https" else 80)


def origin_allowlisted(origin: str, allowlist: list[str]) -> bool:
    return host_allowlisted(host_of(origin), allowlist, origin_port(origin))


# ---------------------------------------------------------------- scope


@dataclass
class Scope:
    origin: str
    allowed_paths: list[str] = field(default_factory=lambda: ["/"])
    max_concurrency: int = 2
    test_windows: list[str] = field(default_factory=list)
    include_subdomains: bool = False  # DNS-verified targets may cover subdomains
    # Unverified public sites run read-only: GET/HEAD only, no WebSockets, no sign-in (see docs/PROTECTIONS.md).
    read_only: bool = False
    # Read-only runs: robots.txt rules for our product token (or '*'), as (allow, pattern) pairs.
    robots_rules: list[tuple[bool, str]] = field(default_factory=list)

    def allows_url(self, url: str) -> bool:
        try:
            parts = urlsplit(url)
        except ValueError:
            return False
        if parts.scheme in ("about", "data", "blob"):
            return True
        if parts.scheme not in ("http", "https"):
            return False
        try:
            if not self.allows_origin(origin_of(url)):
                return False
        except ValueError:
            return False
        path = parts.path or "/"
        if not any(_path_matches(path, p) for p in self.allowed_paths):
            return False
        return not self.robots_rules or robots_allows(self.robots_rules, _robots_path(parts))

    def robots_disallows(self, url: str) -> bool:
        """True for a URL on this scope's origin that its robots.txt rules disallow (read-only runs on sites
        nobody authorised). Unlike allowed_paths, this applies to every request, not only page loads: the site
        asked not to be fetched there, and a script or image GET is a fetch too."""
        if not self.robots_rules:
            return False
        try:
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not self.allows_origin(origin_of(url)):
                return False
        except ValueError:
            return False
        return not robots_allows(self.robots_rules, _robots_path(parts))

    def allows_origin(self, origin: str) -> bool:
        if origin == self.origin:
            return True
        if self.include_subdomains:
            base = urlsplit(self.origin)
            cand = urlsplit(origin)
            if cand.scheme == base.scheme and (cand.hostname or "").endswith("." + (base.hostname or "")):
                return True
        return False

    def in_test_window(self, now: datetime | None = None) -> bool:
        if not self.test_windows:
            return True
        now = now or utcnow()
        return any(_in_window(w, now) for w in self.test_windows)

    def to_dict(self) -> dict:
        return {
            "allowed_paths": self.allowed_paths,
            "max_concurrency": self.max_concurrency,
            "test_windows": self.test_windows,
            "include_subdomains": self.include_subdomains,
            "read_only": self.read_only,
            "robots_rules": [list(r) for r in self.robots_rules],
        }


def _path_matches(path: str, pattern: str) -> bool:
    if pattern == "/":
        return True
    if "*" in pattern:
        return fnmatch.fnmatchcase(path, pattern)
    return path == pattern or path.startswith(pattern.rstrip("/") + "/")


_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
_WINDOW_RE = re.compile(
    r"^(?P<d1>[a-z]{3})(?:-(?P<d2>[a-z]{3}))?\s+(?P<h1>\d{1,2}):(?P<m1>\d{2})-(?P<h2>\d{1,2}):(?P<m2>\d{2})\s*(?:utc)?$",
    re.IGNORECASE,
)


def _in_window(window: str, now: datetime) -> bool:
    m = _WINDOW_RE.match(window.strip())
    if not m:
        return False
    d1 = _DAYS.index(m["d1"].lower()) if m["d1"].lower() in _DAYS else None
    d2 = _DAYS.index(m["d2"].lower()) if m["d2"] and m["d2"].lower() in _DAYS else d1
    if d1 is None or d2 is None:
        return False
    day = now.weekday()
    days = range(d1, d2 + 1) if d1 <= d2 else [*range(d1, 7), *range(d2 + 1)]
    if day not in days:
        return False
    start = int(m["h1"]) * 60 + int(m["m1"])
    end = int(m["h2"]) * 60 + int(m["m2"])
    minute = now.hour * 60 + now.minute
    return start <= minute < end if start <= end else (minute >= start or minute < end)


def validate_window(window: str) -> bool:
    return bool(_WINDOW_RE.match(window.strip()))


# ---------------------------------------------------------------- robots.txt (read-only runs, RFC 9309)


_UNRESERVED = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_URL_SAFE = _UNRESERVED | frozenset(":/?#[]@!$&'()*+,;=%")  # RFC 3986 reserved characters, and '%', stay as is
_HEX = frozenset("0123456789abcdefABCDEF")


def _robots_path(parts) -> str:
    return (parts.path or "/") + (f"?{parts.query}" if parts.query else "")


def _robots_norm(s: str) -> str:
    """One spelling for a robots.txt pattern or a URL path, as RFC 9309 2.2.2 asks before comparing them:
    non-ASCII characters (as UTF-8) and other characters a URL can't hold literally are percent-encoded,
    escapes get upper-case hex, and escaped unreserved characters (letters, digits, '-', '.', '_', '~') are
    decoded. So 'Disallow: /über' matches the browser's /%C3%BCber, and /%c3%bc matches /%C3%BC."""
    if "%" not in s and all(c in _URL_SAFE for c in s):
        return s
    out: list[str] = []
    i = 0
    while i < len(s):
        c = s[i]
        esc = s[i + 1:i + 3]
        if c == "%" and len(esc) == 2 and esc[0] in _HEX and esc[1] in _HEX:
            ch = chr(int(esc, 16))
            out.append(ch if ch in _UNRESERVED else "%" + esc.upper())
            i += 3
            continue
        out.append(c if c in _URL_SAFE else "".join(f"%{b:02X}" for b in c.encode("utf-8", "surrogatepass")))
        i += 1
    return "".join(out)


def parse_robots(text: str) -> list[tuple[bool, str]]:
    """The (allow, pattern) rules that apply to AX Launchpad: the groups naming our product token, else
    the '*' groups. An empty Disallow adds no rule. Patterns are normalised (_robots_norm)."""
    # A UTF-8 byte-order mark (Notepad and IIS write one) would otherwise hide the first User-agent line,
    # and with it the first group's rules.
    text = text[1:] if text.startswith("﻿") else text
    groups: list[tuple[list[str], list[tuple[bool, str]]]] = []
    agents: list[str] = []
    rules: list[tuple[bool, str]] | None = None
    for raw in text.splitlines()[:50_000]:
        line = raw.split("#", 1)[0].strip()
        key, sep, val = line.partition(":")
        if not sep:
            continue
        key, val = key.strip().lower(), val.strip()
        if key == "user-agent":
            if rules is not None:  # a user-agent line after rules starts a new group
                groups.append((agents, rules))
                agents, rules = [], None
            agents.append(val.split("/", 1)[0].strip().lower())
        elif key in ("allow", "disallow") and agents:
            rules = rules if rules is not None else []
            if val and len(rules) < 2000:
                rules.append((key == "allow", _robots_norm(val[:500])))
    if agents:
        groups.append((agents, rules or []))
    ours = [r for a, rs in groups if ROBOTS_TOKEN in a for r in rs]
    if any(ROBOTS_TOKEN in a for a, _ in groups):
        return ours
    return [r for a, rs in groups if "*" in a for r in rs]


def _robots_match(pattern: str, path: str) -> bool:
    """RFC 9309 path pattern: '*' matches any run of characters, a trailing '$' anchors the end.
    Matched segment by segment (no regex, so no backtracking on hostile patterns)."""
    end = pattern.endswith("$")
    parts = (pattern[:-1] if end else pattern).split("*")
    if not path.startswith(parts[0]):
        return False
    pos = len(parts[0])
    if len(parts) == 1:
        return pos == len(path) if end else True
    for seg in parts[1:-1]:
        i = path.find(seg, pos)
        if i < 0:
            return False
        pos = i + len(seg)
    last = parts[-1]
    if end:
        return len(path) - len(last) >= pos and path.endswith(last)
    return path.find(last, pos) >= 0


def robots_allows(rules: list[tuple[bool, str]], path: str) -> bool:
    """The longest matching rule wins; on a tie, Allow wins. /robots.txt itself is always allowed.
    `rules` come from parse_robots (already normalised); `path` is normalised here."""
    path = _robots_norm(path)
    if path == "/robots.txt":
        return True
    best: tuple[int, bool] | None = None
    for allow, pat in rules:
        if _robots_match(pat, path) and (best is None or len(pat) > best[0] or (len(pat) == best[0] and allow)):
            best = (len(pat), allow)
    return best is None or best[1]


_ROBOTS_CACHE: dict[str, tuple[datetime, list[tuple[bool, str]] | None, str]] = {}


def fetch_robots(origin: str) -> tuple[list[tuple[bool, str]] | None, str]:
    """(rules, note) for a read-only run. rules is None when robots.txt can't be read (5xx, network error,
    a redirect to another site): RFC 9309 says to assume everything is disallowed then. A 4xx means no
    rules. Cached for 10 minutes per origin."""
    from . import RUN_HEADER, user_agent_suffix

    hit = _ROBOTS_CACHE.get(origin)
    if hit and hit[0] > utcnow():
        return hit[1], hit[2]
    rules: list[tuple[bool, str]] | None
    host = host_of(origin)
    url = origin + "/robots.txt"
    try:
        if not is_loopback_host(host) and is_private_host(host):
            raise ValueError("resolves to a private address")
        with httpx.Client(timeout=8, follow_redirects=False) as c:
            for _ in range(5):
                with c.stream("GET", url, headers={"User-Agent": f"AXLaunchpad-robots {user_agent_suffix()}",
                                                   RUN_HEADER: "robots"}) as r:
                    if r.is_redirect and r.headers.get("location"):
                        nxt = str(httpx.URL(url).join(r.headers["location"]))
                        if origin_of(nxt) != origin:
                            raise ValueError(f"robots.txt redirects to another site ({host_of(nxt)})")
                        url = nxt
                        continue
                    if 400 <= r.status_code < 500:
                        rules, note = [], f"robots.txt not found ({r.status_code}): no rules"
                        break
                    if r.status_code != 200:
                        raise ValueError(f"robots.txt returned {r.status_code}")
                    body = b""
                    for chunk in r.iter_bytes():
                        body += chunk
                        if len(body) > MAX_ROBOTS_BYTES:
                            body = body[:MAX_ROBOTS_BYTES]
                            break
                    rules = parse_robots(body.decode("utf-8", "replace"))
                    note = f"robots.txt: {len(rules)} rule(s) apply"
                    break
            else:
                raise ValueError("robots.txt redirects too many times")
    except (httpx.HTTPError, ValueError) as e:
        rules, note = None, f"robots.txt could not be read ({str(e)[:120]}), so every page counts as disallowed"
    _ROBOTS_CACHE[origin] = (utcnow() + timedelta(minutes=10), rules, note)
    return rules, note


def scope_from_declaration(origin: str, decl: dict, include_subdomains: bool = False) -> Scope:
    paths = decl.get("allowed_paths") or ["/"]
    if not isinstance(paths, list) or not all(isinstance(p, str) and p.startswith("/") for p in paths):
        paths = ["/"]
    try:
        conc = int(decl.get("max_concurrency", 2))
    except (TypeError, ValueError):
        conc = 2
    windows = [w for w in (decl.get("test_windows") or []) if isinstance(w, str) and validate_window(w)]
    return Scope(
        origin=origin,
        allowed_paths=paths[:50],
        max_concurrency=max(1, min(conc, 32)),
        test_windows=windows[:20],
        include_subdomains=include_subdomains,
    )


def scope_for_target(t: Target) -> Scope:
    s = t.scope or {}
    return Scope(
        origin=t.origin,
        allowed_paths=s.get("allowed_paths") or ["/"],
        max_concurrency=int(s.get("max_concurrency") or 2),
        test_windows=s.get("test_windows") or [],
        include_subdomains=bool(s.get("include_subdomains")),
        read_only=bool(s.get("read_only")),
        robots_rules=[(bool(a), str(p)) for a, p in (s.get("robots_rules") or [])],
    )


# ---------------------------------------------------------------- verification


@dataclass
class VerificationResult:
    status: str  # verified | failed | exempt | allowlisted
    method: str | None
    message: str
    scope: Scope


def _verify_headers() -> dict[str, str]:
    """Verification fetches are labelled like all our traffic: they go to sites nobody has authorised yet."""
    from . import RUN_HEADER, user_agent_suffix

    return {"User-Agent": f"AXLaunchpad-verify {user_agent_suffix()}", RUN_HEADER: "verify"}


def _fetch_well_known(origin: str) -> dict | None:
    url = origin + WELL_KNOWN_PATH
    host = host_of(origin)
    # SSRF guard: a public target must not resolve to a private address at fetch time.
    if not is_loopback_host(host) and is_private_host(host):
        return None
    try:
        with httpx.Client(timeout=8, follow_redirects=False) as c:  # noqa: SIM117
            with c.stream("GET", url, headers={"Accept": "application/json", **_verify_headers()}) as r:
                if r.status_code != 200:
                    return None
                body = b""
                for chunk in r.iter_bytes():
                    body += chunk
                    if len(body) > MAX_WELL_KNOWN_BYTES:
                        return None
        data = json.loads(body.decode("utf-8", "replace"))
        return data if isinstance(data, dict) else None
    except (httpx.HTTPError, ValueError):
        return None


def _same_token(value: str, token: str) -> bool:
    return secrets.compare_digest(value.strip().encode("utf-8", "replace"), token.encode("utf-8", "replace"))


def _header_has_token(origin: str, token: str) -> bool:
    """`AX-Launchpad-Verify: <token>` (or `axl-verify=<token>`) on the response to GET / (not followed:
    an edge rule that adds the header to every response covers redirects too). Headers only; no body read."""
    host = host_of(origin)
    if not is_loopback_host(host) and is_private_host(host):
        return False
    try:
        with httpx.Client(timeout=8, follow_redirects=False) as c:  # noqa: SIM117
            with c.stream("GET", origin + "/", headers=_verify_headers()) as r:
                values = r.headers.get_list(VERIFY_HEADER)
    except httpx.HTTPError:
        return False
    for v in values[:10]:
        for part in v.split(",")[:10]:
            part = part.strip()
            part = part[len("axl-verify="):] if part.startswith("axl-verify=") else part
            if part and _same_token(part, token):
                return True
    return False


def _dns_txt_values(name: str) -> list[str]:
    try:
        import dns.resolver

        answers = dns.resolver.resolve(name, "TXT", lifetime=6)
    except Exception:  # noqa: BLE001 - NXDOMAIN, timeout, no resolver...
        return []
    vals = []
    for rdata in answers:
        try:
            vals.append(b"".join(rdata.strings).decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001
            continue
    return vals


def check_target(origin: str, token: str, allowlist: list[str]) -> VerificationResult:
    host = host_of(origin)
    if is_loopback_host(host) and not SERVER_MODE:
        decl = _fetch_well_known(origin) or {}
        return VerificationResult("exempt", "exempt", "Loopback targets are exempt when running locally.",
                                  scope_from_declaration(origin, decl))
    internal = is_loopback_host(host) or is_private_host(host)
    # The allowlist is for internal hosts (no public DNS / can't serve a well-known file to us). A public
    # site always needs proof of ownership, whatever the allowlist says.
    if internal and origin_allowlisted(origin, allowlist):
        decl = _fetch_well_known(origin) or {}
        return VerificationResult("allowlisted", "allowlist", "Host is on the admin allowlist.",
                                  scope_from_declaration(origin, decl))
    if internal:
        return VerificationResult(
            "failed", None,
            "This host is on a private network or this machine. Ask an admin to add it (e.g. "
            f"{host}:{origin_port(origin)}) to the allowlist in Settings.",
            Scope(origin=origin),
        )
    # DNS: check the host and each parent domain (a TXT on the parent covers subdomains).
    labels = host.split(".")
    for i in range(max(1, len(labels) - 1)):
        domain = ".".join(labels[i:])
        if f"axl-verify={token}" in _dns_txt_values(DNS_PREFIX + domain):
            decl = _fetch_well_known(origin) or {}
            return VerificationResult("verified", "dns", f"DNS TXT record found on {DNS_PREFIX}{domain}.",
                                      scope_from_declaration(origin, decl, include_subdomains=True))
    decl = _fetch_well_known(origin)
    if decl is not None and _same_token(str(decl.get("verify", "")), token):
        return VerificationResult("verified", "well_known", "Well-known file matched.",
                                  scope_from_declaration(origin, decl))
    if _header_has_token(origin, token):
        return VerificationResult("verified", "header", f"{VERIFY_HEADER} response header found on {origin}/.",
                                  scope_from_declaration(origin, decl or {}))
    return VerificationResult(
        "failed", None,
        "No matching DNS TXT record, well-known file or verification header found. See the instructions and "
        "try again.",
        Scope(origin=origin),
    )


def instructions(origin: str, token: str) -> dict[str, str]:
    """How to verify a target. Internal hosts can only be allowlisted; with an organisation token
    configured, that's the value to publish (a per-target token keeps working for this database only)."""
    from .config import get_config

    host = host_of(origin)
    entry = f"{host}:{origin_port(origin)}"
    if is_loopback_host(host) or is_private_host(host):
        note = (f"not accepted for private or local addresses: an admin adds {entry} to the allowlist "
                f"(axl settings set allowlist '[\"{entry}\"]', or Settings in the web UI)")
        return {"dns": note, "well_known": note, "header": note, "allowlist": entry, "private": "yes",
                "attest": "", "read_only": ""}
    cfg = get_config()
    token = cfg.verification_token or token
    strict = cfg.require_ownership_proof
    return {
        "dns": f'{DNS_PREFIX}{host}  TXT  "axl-verify={token}"',
        "well_known": f'{origin}{WELL_KNOWN_PATH}  →  {{"verify": "{token}", "contact": "qa@yourcompany.example", '
        f'"allowed_paths": ["/"], "max_concurrency": 2}}',
        "header": f"{VERIFY_HEADER}: {token}   (on responses from {origin}/; an edge, CDN or load-balancer rule works)",
        "allowlist": "",
        "private": "",
        "attest": "" if strict else (f'axl attest {origin} --reason "who approved this test, e.g. a change ticket" '
                                     "(admins; expires, audited, shown on every report)"),
        "read_only": "" if strict else ("run with --read-only (page loads only: GET and HEAD requests, no sign-in, "
                                        "robots.txt respected)"),
    }


def verify_target_row(t: Target, allowlist: list[str]) -> Target:
    res = check_target(t.origin, t.token, allowlist)
    from .config import get_config

    org = get_config().verification_token
    if res.status == "failed" and org and org != t.token:
        alt = check_target(t.origin, org, allowlist)
        if alt.status == "verified":
            t.token, res = org, alt
    if res.status == "failed" and t.verification_status == "attested" and not _expired(t):
        return t  # no proof published (yet): the admin's attestation still stands until it expires
    t.verification_status = res.status
    t.verification_method = res.method
    t.verification_message = res.message
    if res.status in ("verified", "exempt", "allowlisted"):
        t.verified_at = utcnow()
        t.expires_at = utcnow() + VERIFY_TTL if res.status == "verified" else None
        t.scope = res.scope.to_dict()
    else:
        # When we last looked for proof, so read-only runs don't fetch it again every time (VERIFY_RECHECK).
        t.scope = {**(t.scope or {}), "checked_at": utcnow().isoformat() + "Z"}
    return t


def _checked_recently(t: Target) -> bool:
    try:
        at = datetime.fromisoformat(str((t.scope or {}).get("checked_at", "")).rstrip("Z"))
    except ValueError:
        return False
    return utcnow() - at < VERIFY_RECHECK


def _expired(t: Target) -> bool:
    return bool(t.expires_at and t.expires_at < utcnow())


def is_target_usable(t: Target, allowlist: list[str] | None = None, read_only: bool = False) -> tuple[bool, str]:
    """Whether a run may test `t`. With read_only, an unauthorised public site is usable too (page loads
    only), unless strict mode (require_ownership_proof) is on."""
    ok, why = _usable(t, allowlist)
    if ok or not read_only:
        return ok, why
    from .config import get_config

    if get_config().require_ownership_proof:
        return False, f"{why}; read-only runs on unverified sites are off here (require_ownership_proof)"
    host = host_of(t.origin)
    if is_loopback_host(host) or is_private_host(host):
        return False, why  # internal hosts always need the allowlist, read-only or not
    return True, "read-only: not verified"


def _usable(t: Target, allowlist: list[str] | None) -> tuple[bool, str]:
    if t.verification_status == "attested":
        from .config import get_config

        if get_config().require_ownership_proof:
            return False, (f"{t.origin} was authorised by an admin's attestation, which this deployment doesn't "
                           "accept (require_ownership_proof); verify it with DNS, the well-known file or the header")
        if _expired(t):
            return False, f"the attestation for {t.origin} expired; attest again or verify ownership"
        return True, ""
    if t.verification_status == "exempt":
        if SERVER_MODE and not origin_allowlisted(t.origin, allowlist or []):
            return False, f"{t.origin} is on this machine; in server mode it must be on the admin allowlist"
        return True, ""
    if t.verification_status == "allowlisted":
        if allowlist is not None and not origin_allowlisted(t.origin, allowlist):
            return False, f"{t.origin} is no longer on the allowlist; verify it or ask an admin"
        host = host_of(t.origin)
        if not (is_loopback_host(host) or is_private_host(host)):
            return False, (f"{t.origin} is a public site: the allowlist only covers internal hosts, so it must be "
                           "verified with DNS or the well-known file")
        return True, ""
    if t.verification_status != "verified":
        return False, f"target {t.origin} is not verified ({t.verification_status})"
    if t.expires_at and t.expires_at < utcnow():
        return False, f"verification for {t.origin} expired; verify again"
    return True, ""


def get_or_create_target(base_url: str, name: str | None, actor: str, allowlist: list[str],
                         read_only: bool = False) -> Target:
    """Find the target for an origin, creating (and attempting verification) if new. An existing target that
    isn't usable is re-checked; for a read-only run (which may go ahead without proof) at most once per
    VERIFY_RECHECK, so a site nobody authorised doesn't get a verification fetch with every run."""
    origin = origin_of(base_url)
    with session() as s:
        from sqlalchemy import select

        t = s.scalar(select(Target).where(Target.origin == origin))
        if t is None:
            t = Target(name=name or origin, base_url=origin, origin=origin, token=new_token(), created_by=actor)
            s.add(t)
            verify_target_row(t, allowlist)
        elif (t.verification_status not in ("verified", "exempt", "allowlisted", "attested") or (
            t.expires_at and t.expires_at < utcnow()
        ) or not is_target_usable(t, allowlist)[0]) and not (read_only and _checked_recently(t)):
            verify_target_row(t, allowlist)
        s.flush()
        s.refresh(t)
        s.expunge(t)
        return t


# ---------------------------------------------------------------- attestation


def attest_target(base_url: str, actor: str, reason: str, days: int = 30, paths: list[str] | None = None) -> Target:
    """Record that `actor` (an admin) authorised testing a public site that can't publish a DNS record,
    file or header (e.g. the domain belongs to another team). Expires (at most 90 days), is audited, and
    every report names who attested and why. Refused in strict mode (require_ownership_proof)."""
    from .config import get_config
    from .db import audit

    if get_config().require_ownership_proof:
        raise ValueError("this deployment only accepts proof of ownership (require_ownership_proof): publish the "
                         "DNS record, well-known file or verification header instead")
    reason = " ".join((reason or "").split())
    if not 8 <= len(reason) <= 300:
        raise ValueError("--reason must say who authorised the test and why (8-300 characters), e.g. a change "
                         "ticket or an approver's name")
    if not 1 <= days <= ATTEST_MAX_DAYS:
        raise ValueError(f"--days must be between 1 and {ATTEST_MAX_DAYS}")
    paths = paths or ["/"]
    if not all(isinstance(p, str) and p.startswith("/") and len(p) <= 200 for p in paths) or len(paths) > 50:
        raise ValueError("each --path must start with '/' (at most 50)")
    origin = origin_of(base_url)
    host = host_of(origin)
    if is_loopback_host(host) or is_private_host(host):
        raise ValueError(f"{host} is on this machine or a private network: add it to the allowlist instead "
                         f"(axl settings set allowlist '[\"{host}:{origin_port(origin)}\"]')")
    from sqlalchemy import select

    now = utcnow()
    with session() as s:
        t = s.scalar(select(Target).where(Target.origin == origin))
        if t is None:
            t = Target(name=origin, base_url=origin, origin=origin, token=new_token(), created_by=actor)
            s.add(t)
        if t.verification_status == "verified" and not _expired(t):
            raise ValueError(f"{origin} is already verified ({t.verification_method}); no attestation needed")
        t.verification_status, t.verification_method = "attested", "attestation"
        t.verification_message = f"attested by {actor}: {reason}"
        t.verified_at, t.expires_at = now, now + timedelta(days=days)
        scope = Scope(origin=origin, allowed_paths=paths, max_concurrency=2).to_dict()
        scope["attestation"] = {"by": actor, "reason": reason, "at": now.isoformat() + "Z",
                                "expires": t.expires_at.isoformat() + "Z"}
        t.scope = scope
        s.flush()
        s.refresh(t)
        s.expunge(t)
    audit(actor, "target.attested", "target", t.id, origin=origin, reason=reason, days=days, paths=paths)
    return t


def revoke_attestation(base_url: str, actor: str) -> bool:
    from sqlalchemy import select

    from .db import audit

    origin = origin_of(base_url)
    with session() as s:
        t = s.scalar(select(Target).where(Target.origin == origin))
        if t is None or t.verification_status != "attested":
            return False
        t.verification_status, t.verification_method = "pending", None
        t.verification_message = f"attestation revoked by {actor}"
        t.expires_at = None
        t.scope = {}
        tid = t.id
    audit(actor, "target.attestation_revoked", "target", tid, origin=origin)
    return True


# ---------------------------------------------------------------- read-only runs


def scenario_writes(sc: object) -> str | None:
    """Why a journey can't run read-only (it signs in, changes data, or checks a submission), else None."""
    auth = getattr(getattr(sc, "auth", None), "value", "none")
    if auth != "none":
        return "it signs in"
    if getattr(sc, "setup", None) or getattr(sc, "teardown", None):
        return "it has setup or teardown requests"
    for c in getattr(sc, "checks", None) or []:
        if getattr(c, "asked_confirmation_before", None) is not None:
            return "it checks a submission"
        m = getattr(c, "request_made", None)
        if m is not None and m.method.upper() not in ("GET", "HEAD"):
            return "it expects the agent to submit data"
    return None


def steps_outside_scope(sc: object, scope: Scope) -> list[str]:
    """The scenario's setup and teardown requests that the target's scope doesn't cover ("POST /path"): the
    paths a well-known file declares or an attestation names (`--path`) bound these requests too, not only
    the browser."""
    steps = [*(getattr(sc, "setup", None) or []), *(getattr(sc, "teardown", None) or [])]
    return [f"{st.http.method} {st.http.path[:200]}" for st in steps
            if not scope.allows_url(scope.origin + st.http.path)]


def scope_for_run(t: Target, allowlist: list[str] | None, read_only: bool) -> Scope:
    """The scope a job runs under. Authorised targets keep their declared scope (read_only narrows it to
    page loads). An unauthorised public site, allowed only read-only, also gets one request at a time and
    its robots.txt rules; raises ValueError if robots.txt can't be read (RFC 9309: assume disallowed)."""
    authorised, _ = _usable(t, allowlist)
    if authorised:
        scope = scope_for_target(t)
        scope.read_only = scope.read_only or read_only
        return scope
    rules, note = fetch_robots(t.origin)
    if rules is None:
        raise ValueError(note)
    return Scope(origin=t.origin, max_concurrency=1, read_only=True, robots_rules=rules)


def concurrency_limit(t: Target) -> int:
    """Jobs at a time against this target: its declared scope, or 1 for a site nobody authorised
    (read-only runs)."""
    return scope_for_target(t).max_concurrency if _usable(t, None)[0] else 1


def is_unauthorised(t: Target, allowlist: list[str] | None) -> bool:
    """True when only a read-only run may test `t` (no proof, allowlist entry or attestation)."""
    return not _usable(t, allowlist)[0]


def authorization_text(t: Target, allowlist: list[str] | None, read_only: bool) -> str:
    """One line for reports: how this run was allowed to test the site."""
    authorised, _ = _usable(t, allowlist)
    ro = "; read-only (page loads only)" if read_only else ""
    if not authorised:
        return "not verified: read-only run (page loads only, no sign-in, robots.txt respected, labelled traffic)"
    method = t.verification_method or t.verification_status
    if t.verification_status == "attested":
        a = (t.scope or {}).get("attestation") or {}
        return (f"attested by {a.get('by', '?')} on {str(a.get('at', ''))[:10]}: {a.get('reason', '')} "
                f"(expires {str(a.get('expires', ''))[:10]}; ownership not proven){ro}")
    label = {"dns": "DNS TXT record", "well_known": "well-known file", "header": "verification header",
             "allowlist": "admin allowlist (internal host)", "exempt": "this machine (loopback)"}.get(method, method)
    proven = " (ownership proven)" if t.verification_status == "verified" else ""
    return f"{label}{proven}{ro}"
