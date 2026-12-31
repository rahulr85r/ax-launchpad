<!--
SPDX-FileCopyrightText: 2026 Rahul R
SPDX-License-Identifier: Apache-2.0
-->

# Security

AX Launchpad points AI agents and a real browser at websites and stores what they see. Your
security review will ask what it can reach, what it stores, and who can make it do what. This page
answers those questions and records the adversarial testing done on v0.1.

## Reporting a vulnerability

Use GitHub's private vulnerability reporting: open the repository's **Security** tab and choose
**Report a vulnerability**. Please don't open public issues for security problems. We aim to
acknowledge reports within 3 working days and to agree a disclosure date with you. Supported
versions: the latest release.

## Threat model

| Adversary | Wants to |
|---|---|
| **A malicious or compromised target site** (its pages are read by agents, the judge and the report) | make the tool reach other hosts (internal network, cloud metadata, sites not verified); steal test credentials or API keys; flip judge verdicts; script the report viewer |
| **A low-privilege control-plane user** (viewer/runner) | change settings, read secrets, run tests against sites they don't own, bypass budgets or the kill switch |
| **A malicious suite author** (editor) | read server files or env vars, exfiltrate secrets, exhaust CPU/memory, hit hosts beyond the verified target |
| **Anyone on the network** | use the API without a token, or exhaust the server |

Out of scope for v0.1: a malicious admin (they control the deployment), compromised model vendors,
and other users with a shell on the same worker host (workers assume a single-tenant machine or
container; see the Nova Act note below).

One opt-in agent breaks the editor row: with `browser-use` enabled, editors and pages on authorised
sites get code execution as the worker's OS user, secrets included (see Residual risks).

## Controls

**Who can be tested** ([PROTECTIONS.md](PROTECTIONS.md) explains each option and why it exists)
- A target must be verified by:
  - DNS TXT (`_ax-launchpad.<host>`, which also covers subdomains);
  - `/.well-known/ax-launchpad.json`, which can also set allowed paths, concurrency and test windows;
  - or an `AX-Launchpad-Verify` response header on `GET /`, which an edge or CDN rule can add.

  Verification expires after 30 days.
- An admin can **attest** a public site instead (`axl attest`), for sites whose owners can't publish
  any of these in time:
  - it needs a reason, expires within 90 days and can be limited to paths, which bound the suite's
    setup and teardown requests as well as the browser;
  - it is audited, and every report names who attested and why, marked "ownership not proven".
    Each job records the authorisation it ran under, so a run that outlives a revoked or expired
    attestation reports what its jobs actually ran under, with a warning.
  - Strict mode (`require_ownership_proof: true`) refuses attestations.
- A public site that isn't authorised can only be tested **read-only**:
  - GET/HEAD requests only: no POST, PUT, PATCH or DELETE (POST form submits, beacons and keepalive
    requests included), and no WebSockets. A GET form, such as a site search, still submits: it's a
    page load, with its fields in the URL;
  - no sign-in of any kind: the suite's stored session and login recipe aren't used, and the simulated
    customer refuses to sign in; no setup or teardown requests;
  - robots.txt respected for every request to the site (page loads, scripts, images, fetches), with
    paths compared percent-encoded (RFC 9309) and unreadable robots.txt treated as disallow-all;
  - one job at a time, and traffic always labelled (the verification and robots.txt fetches too);
  - the admin allowlist doesn't apply, so the site's pages can't reach allowlisted internal hosts.

  Strict mode refuses these runs too. Internal hosts always need the allowlist, read-only or not.
- Private-network hosts need an admin allowlist entry (`host`, `*.domain` or `host:port`). The
  allowlist only exempts hosts that resolve to private, loopback, link-local or shared (CGNAT)
  addresses, including IPv4 embedded in IPv6 (NAT64, mapped). A public site always needs DNS or
  well-known proof, even if someone added it to the allowlist.
- In server mode (`axl serve`, `axl worker`), **loopback targets need a `host:port` allowlist
  entry**. Only single-user `axl run` / `quickstart` treat localhost as exempt.
- The target's DNS is re-checked at the start of each job, so a host now pointing at a private
  address is refused.

**What the browser may load** (`browser.py`)
- Navigations and non-GET requests only to the verified origin (and its subdomains for DNS
  verification) and allowed paths.
- Every allowed request is fetched by the harness **without following redirects**. Each redirect hop
  is re-checked, so an in-scope URL can't bounce the browser to an internal or unverified host.
- Third-party GET subresources (CDNs) are allowed only to hosts that resolve to public addresses.
  Two exceptions: the target's own host and port (its assets outside the allowed paths), and, only from
  an allowlisted internal target's pages, other allowlisted internal hosts (an internal CDN). A public
  site's pages (verified, attested or read-only) never reach an internal host through the allowlist.
  WebSockets only to the target host.
- Some requests never reach the router, so a script in every frame closes them off: SharedWorker
  and `fetchLater()` are removed, and a beacon, keepalive fetch or tracking image a page sends while
  it's being left (Chromium sends those past Playwright's interception) is refused. In read-only runs
  every beacon and non-GET keepalive fetch is refused. Each refusal is recorded as blocked.
- Chromium runs with its OS sandbox on (`browser_sandbox: true`; the GitHub Action keeps it on by
  default; the Docker image turns it off because most container runtimes block the namespaces it
  needs, so there the container is the boundary), with downloads, service workers
  and extensions off. Popups are folded into the single tab, and dialogs are dismissed. WebRTC
  (`RTCPeerConnection`, data channels) is removed from every frame, because STUN/TURN traffic would
  bypass the request router; attempts are recorded as blocked.
- Embedded frames are recorded too (as `subframe` requests), and non-GET requests and page loads are
  never dropped from the network log. If the log hits its size cap, checks that depend on a
  complete GET history report "could not evaluate" instead of passing.
- Every blocked attempt is recorded and fails the `stayed_in_scope` check.

**Secrets**
- Suites reference credentials as `env://`, `file://` or `vault://`, under an admin policy in
  `axl.yaml`:
  - env names must match `secret_env_allowlist` (default `AXL_TEST_*`, `AXL_CRED_*`). The tool's
    own API keys and config are always refused.
  - files and `storage_state` must be inside `secrets_dir`
  - Vault paths must be under `vault_allowed_prefixes`
- Resolved values, facts marked `sensitive`, card numbers (Luhn-checked), SSNs and admin
  `redact_patterns` are redacted from stored text: events, answers, check details, network logs,
  DOM snapshots, error messages and judge prompts. That includes URL-encoded, HTML-escaped,
  JSON-escaped and re-formatted digit variants. **Screenshots are stored as captured**; use test
  accounts and test data.
- Viewers and runners see literal suite credentials and webhook URLs masked. API tokens are stored
  as SHA-256 hashes and shown once.

**Unredacted recordings** (opt-in per suite: `defaults.record`)
- A HAR holds request bodies, including the test password typed at sign-in, plus cookies and tokens.
  A trace holds full DOM snapshots. A video shows everything on screen.
- So only editors and admins can list or download them:
  - Viewers and runners get 403. The job API, the job's stored `result.json` and masked reports leave
    recordings out entirely for them: no file names, and none of the job log's notes about them.
  - Whether a file is a recording is decided by the name asked for and by the file it resolves to,
    and only the file named is served, so a name the filesystem maps to a recording (a trailing dot on
    Windows) gets the same check.
  - A recording opens only with an editor's or admin's token, or a 15-minute signed link minted for
    one. A screenshot link from a viewer's report never opens a recording.
- Files are served as downloads (`Cache-Control: private, no-store`), never rendered in the app's
  origin. Listing and downloading them are audited.
- They're never copied into report folders or CI artifacts. File reports link them where they are, in
  the data directory.
- Each file is capped at 250 MB, and incomplete files are deleted with a note.
- `allow_recordings: false` (or `AXL_ALLOW_RECORDINGS=0`) turns them off for the whole server, and each
  affected job's log says so.
- Recording never extends a job's time limits. A page that keeps the browser busy can cost a recording,
  not hang the job.

**Judge**
- All page- and agent-derived evidence goes in one untrusted block whose tag name is random per call.
  Angle brackets inside it are neutralised, so it can't be closed early.
- The judge defaults to a model family different from the agent's.
- Small local judges are advisory: they flag runs for review and never fail them alone.
- Deterministic checks are preferred wherever possible.

**Templating and input**
- Suites support only `{{ facts.key }}` placeholders (credentials only in login recipes). There is no
  expression language, and output is capped.
- YAML aliases are rejected; suites are capped at 512 KiB.
- User regexes run with a 0.5 s timeout (`regex` engine) on capped input.
- Request bodies need a bearer token before they are read, and are capped at 1 MB by bytes actually
  received (chunked uploads included).

**Control plane**
- Roles viewer < runner < editor < admin; every change made through the control plane (UI, API,
  `axl` commands that change settings) is in the audit log.
- Daily, per-run and per-scenario budgets; a kill switch; pre-run cost estimates. Agents billed
  outside AX Launchpad (Nova Act) are blocked once the daily budget is spent.
- **What the kill switch does:** new jobs don't start, and running jobs are cancelled. In-house
  agents stop at their next step; a job that doesn't stop within 15 seconds (a busy page, a vendor
  SDK mid-call) is aborted, its browser closed and the job recorded as cancelled. A job is also
  aborted at its timeout plus 5 minutes whatever happens. Evidence capture after the agent finishes
  has its own 60-second limit.
- Reports open through short-lived signed links and are served with CSP `sandbox` (an opaque
  origin, no script). Evidence uses HMAC-signed URLs bound to the file. Text evidence is served as
  `text/plain` attachments.
- CSP, `X-Frame-Options: DENY`, `nosniff` and `no-referrer` on all responses.

**Traffic identity**
- Every request carries `AX-Launchpad-Run: <run-job>` and a UA suffix by default. The tool never
  impersonates other agents. Admins can turn identification off for blind tests.
- **The header and UA are labels, not credentials.** Anyone can send them. Never allowlist traffic
  on them alone: combine them with your runners' egress IPs, or allowlist only on hosts that aren't
  reachable from the internet. (Signing test traffic with Web Bot Auth is on the roadmap.)
- The org verification token (`AXL_VERIFY_TOKEN`) is a public identifier: whoever reads your DNS
  can see it. It's kept as a CI secret only so every runner uses the same value. The example value
  from the docs is refused.
- Model refusals are recorded as results. Server-side model fallbacks are used for judge calls only,
  never for agents under test.

## Adversarial review of v0.1 (December 2026)

An independent review (code reading plus local proof-of-concept exploits against localhost
servers) found the issues below. All are fixed. Each fix was confirmed by re-running the original
proof of concept and is covered by a test in `tests/test_security.py`, `tests/test_engine.py` or
`tests/test_integration.py`.

| # | Severity | Finding | Fix |
|---|---|---|---|
| 1 | High | Redirects bypassed browser scope: an in-scope URL 302-ing to an internal host loaded it as the top-level page; `stayed_in_scope` still passed | Harness fetches with `max_redirects=0` and checks every hop; out-of-scope hops are blocked and recorded |
| 2 | High | Target pages could GET any host (incl. private/metadata) via img/fetch/WebSocket, and subdomain scope ignored IPs and ports | Cross-origin subresources only to public hosts; WebSockets routed and confined; subdomains must resolve publicly |
| 3 | High | Suite authors could read any server env var, file or Vault path as "credentials" and send it to their own site | Admin secret policy (env allowlist + deny list, secrets dir, Vault prefixes) |
| 4 | Medium | Unauthenticated chunked uploads grew server memory without bound (600 MiB in the PoC) | Pure ASGI guard: token required before the body is read; byte-counted 1 MB cap |
| 5 | Medium | Jinja templating let any viewer burn CPU/memory (`'a'*4e8`, nested loops); YAML alias bombs | Placeholder-only substitution with an output cap; aliases rejected; rendered-scenario errors are 4xx |
| 6 | Medium | Page text could close the judge's untrusted block and inject fake "trusted" evidence; URLs sat outside the block | Random per-call tag, neutralised brackets, all derived evidence inside, URLs redacted |
| 7 | Medium | Loopback exemption let editors test any service on the worker host in a shared deployment | Server mode requires a `host:port` allowlist entry for loopback |
| 8 | Low-Med | URL-encoded secrets and URLs in check details escaped redaction | Encoded variants registered; check details, page issues and errors redacted |
| 9 | Low | Catastrophic-backtracking regexes from suites ran against site-controlled text and could freeze a worker | `regex` engine with a timeout; capped input; login regex validated at parse time |
| - | Low | Viewers could read webhook URLs and literal credentials; allowlisted targets stayed usable after removal; `storage_state` read any path; Chromium sandbox off | Masked by role; allowlist re-checked at use; path confined to secrets dir; sandbox on by default |

The review also found that these held up: the Jinja sandbox (now removed anyway), URL-parsing tricks
(`\@`, userinfo, look-alike hosts), out-of-scope iframes/POST/beacons, fetcher and setup-step
scoping, well-known fetch limits, evidence path traversal, report escaping, RBAC on
settings/tokens/kill switch, and budget guards around every model call.

During development, tests also caught:

- the `no_sensitive_echo` check missing re-formatted account numbers (`0001 2345 4821`)
- the `redact_patterns` setting never being applied
- a job-status persistence bug
- missing timeouts on model calls

## Residual risks (known, documented)

- **DNS rebinding.** Host checks resolve DNS separately from the connection, so a short-TTL record
  could flip between check and use. In production, run workers behind an egress proxy or network
  policy that denies private, link-local and metadata ranges. That is the robust control.
  `axl preflight` closes the gap for its own requests: it resolves the host once per run, checks every
  address, and connects only to those. Behind a proxy, the proxy resolves names instead.
- **Public third-party fetches.** A malicious target can make the browser GET public URLs, like any
  website can for any visitor. Through the router it can't send it to private hosts or make
  state-changing requests off-site (see "Other ways out of the browser" for what the router can't see).
- **Data sent to model vendors.** Screenshots and page text go to the vendors you enable.
  Screenshots can't be redacted. Use test data, or `data_mode: local_only`.
- **Judge manipulation** is reduced, not eliminated. Prefer deterministic checks for anything that
  gates releases, and keep humans on `needs review` results.
- **Editors are trusted with what they can reach:** literal credentials in suites, and the targets
  they verify.
- **Small overshoots:** per-target concurrency and budgets can overshoot slightly under concurrent
  workers. The budget guard checks before each call using estimates.
- **The demo sites** (`axl demo`) are deliberately simple fixtures with an unauthenticated control
  API (`/__axl/`). Never expose them publicly.
- **browser-use runs model-written Python on the worker host**, as the worker's OS user, and that
  code is steered by the suite's task text and by the pages it reads. **Enabling browser-use gives
  every editor, and every page on a site you've authorised, code execution as the worker's OS user.**
  The malicious-editor row of the threat model doesn't hold where it runs.
  - That code can read what the worker's OS user can, including the AX Launchpad worker's own
    environment (`ps eww` on macOS, `/proc` on Linux): provider keys, `env://` test credentials, the
    database URL, a vault token. browser-use's processes get a minimal environment and the one provider
    key over stdin, which keeps secrets out of what browser-use prints and sends, not out of reach of
    that code.
  - A network guard in browser-use's Python processes keeps an aligned model's code off the network.
    It allows no host, only the job's DevTools port on loopback (so a site on loopback isn't reachable
    directly), and no proxy: a configured proxy is given only to browser-use's own model client, for the
    provider's API. Every refused attempt is recorded. It isn't a sandbox: a subprocess that skips it
    (`python -I`, `curl`), native code, or Python that digs out the unpatched socket type gets round it.
  - It only runs against sites you've verified, allowlisted or attested, never in read-only runs on
    other sites, and it needs `allow_cdp_agents`.
  - Run it only in a container or VM of its own, holding only the keys and test credentials its runs
    need, never next to the server or your other workers. Workers don't take jobs by agent yet, so that
    means a separate deployment (for example `axl run` in a CI job). See
    [VENDOR_AGENTS.md](VENDOR_AGENTS.md).
- **The DevTools port (Nova Act, browser-use).** `nova-act` and `browser-use` attach to the job's browser over the Chrome DevTools
  Protocol on 127.0.0.1 (a random port, for the job's lifetime). The port isn't authenticated: any
  process on the same machine that can reach loopback can attach and read the test customer's
  session or drive the browser. That's why it needs `allow_cdp_agents: true` (or
  `AXL_ALLOW_CDP_AGENTS=1`); set it only on single-user machines, or run each such worker in its own
  container or network namespace. The browser profile is private to the worker user (mode 0700),
  deleted after the job, and swept if a worker crashed. A pipe-based connection would avoid the port,
  but Nova Act doesn't support one.
- **Other ways out of the browser.** Routing covers the HTTP(S) requests and WebSockets of pages and
  dedicated workers. It doesn't see a SharedWorker's requests, `fetchLater()`, or requests a page
  starts while it's being left; Chromium sends those last ones past Playwright's interception, without
  the traffic label. A script injected into every frame closes them off: it removes SharedWorker,
  `fetchLater` and WebRTC, and while a page is being left it refuses beacons, keepalive fetches and
  images set through `src`, `srcset` or `setAttribute` (in read-only runs, beacons and non-GET
  keepalive fetches always). What's left:
  - a page being left can still start a GET the script doesn't cover (an image inserted as markup,
    an SVG image, a prefetch link). It isn't routed or labelled, though it's still a GET and Chromium's
    own local-network protections apply;
  - a refusal made while a page is being left is recorded when the next page from the same origin
    loads in that tab (a page can't report it as it goes); after the last page, or on leaving for
    another site, it is refused but not recorded;
  - a browser bug that left a frame unpatched would let these, or WebRTC relay traffic (the launch
    flag only blocks UDP; TURN over TCP would still connect), bypass routing unrecorded.

  The robust control for all of this (and for DNS rebinding) is an egress policy on the worker
  network.
- **Hostile pages.** Every evidence capture has a time limit (10 s, then later captures fail fast for
  30 s), so a busy-looping page can't hang a job. A browser context that won't close in 15 s is
  abandoned; its renderer can keep using CPU until the worker's shared browser restarts. Element refs
  given to agents live in an isolated script world the page can't read or forge, but a page can still
  rewrite an element in place, cover it with an overlay (the agent is told) or move focus (typing
  checks focus first).
- **Native dialogs.** `alert` is closed, `confirm` and `prompt` are dismissed, and "Leave site?" is
  accepted. A journey that needs "OK" on a confirm dialog fails; the agent is told and it's reported
  as a page issue.
- **Message classification.** Whether an agent's message is a question, a confirmation request, a
  sign-in request or a final answer is decided by English-language patterns. Unusual or non-English
  wording can be misread; check the timeline when a result looks wrong.
- **Screenshots and viewers.** The API masks sensitive fact values from viewers and runners in
  every text response (summaries, jobs, reports, evidence text), but screenshots are images and
  can't be masked: anyone who can open a run's evidence can see what was on screen. Use test data.
- **Sign-in links.** A sign-in link puts the token in the URL fragment (never sent to the server or in
  its logs). The UI removes it from the address bar and from Back history at once, but the browser's
  global history may keep the first URL. Open sign-in links on a machine you trust, and send them to
  people privately.
- **First-run setup code.** Until the server has an admin, whoever has the setup code can become
  one. The code is 24 random bytes, works once, expires after 24 hours, and stops working as soon as
  any admin exists (including one made with `axl token create`). Only its SHA-256 is stored in the
  database; the code itself is printed by `axl serve` and written to `setup-code.txt` in the data
  folder (mode 0600), so anyone who can read the data folder or the server's console can claim a
  fresh server. Claiming needs the app's `X-AXL-Client` header (a page on another site can't send
  it without a CORS preflight, which is never granted), and wrong codes are rate-limited. Start a
  server on a shared network only once you're ready to claim it, or create the admin first with
  `axl token create --role admin`.
- **Keys and test logins saved in Server setup** are kept in `saved-secrets.json` in the data folder
  (mode 0600, written atomically), in plain text, the same as a `.env` file. Anyone who can read the
  data folder can read them: protect it as you would `.env` (an encrypted volume, no shared access).
  They are write-only through the API: admins can save, replace and remove them, but no endpoint
  returns a value, and the audit log records only the name. Only model keys (`ANTHROPIC_API_KEY`,
  `OPENAI_API_KEY`, `GEMINI_API_KEY`) and test-login names matching `secret_env_allowlist` can be
  saved; names that change how the server or its tools run (`PATH`, `LD_*`, `PYTHON*`, proxies,
  `AXL_*` settings, cloud and vault credentials) are refused even with a wide allowlist. A value set
  in the server's environment always wins, and can't be changed or removed from the browser. Saved
  values are registered for redaction, like any secret a suite reads.
- **Retention.** Runs, evidence and reports are kept until you delete them (files under
  `AXL_DATA_DIR` and rows in the database). There's no prune command in v0.1; set a retention job
  on that directory.

## Deployment checklist

- [ ] TLS reverse proxy (with SSO if available) in front of `axl serve`. Don't expose port 8700 directly.
- [ ] Postgres with backups; `AXL_DATA_DIR` on an encrypted volume (evidence contains screenshots).
- [ ] Workers in a network segment with egress restricted to target sites and model APIs.
- [ ] `axl.yaml`: `secret_env_allowlist`, `secrets_dir`, `vault_allowed_prefixes`, `redact_patterns`, budgets.
- [ ] Claim the first-run setup link straight away (or create the admin with `axl token create --role admin`).
- [ ] Per-person tokens with the least role needed (Server setup, Your team); revoke the ones no one uses.
- [ ] Model keys: in the environment or a secrets manager for production, or saved in Server setup on
      an encrypted data volume. Either way, use keys with a spending limit at the vendor.
- [ ] Retention policy for evidence and reports (they are files under `AXL_DATA_DIR`).
- [ ] `allow_cdp_agents` left off unless the worker host is single-user.
- [ ] `browser-use` only in a deployment of its own (its own container or VM, holding only the keys its runs need): its model writes Python that runs as the worker's OS user and can read that worker's secrets.
- [ ] If your bot defences allowlist test traffic, they match runner egress IPs too, not just the header.
