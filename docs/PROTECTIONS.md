<!--
SPDX-FileCopyrightText: 2026 Rahul R
SPDX-License-Identifier: Apache-2.0
-->

# Protections: what they do, why they're there, how to change them

AX Launchpad drives real browsers. On your own staging site it signs in with test accounts, fills
forms and submits payments, because that's what you're testing. This page lists every protection
that keeps that safe, why it exists, and how to turn it off or route around it.

**Be clear about what these are.** This is open-source software you run yourself. Anyone who forks it
can delete any check here in a minute, and people who want to attack sites don't need this tool.
These protections aren't a barrier against them. They exist for the honest operator:

1. **They stop accidents.** With a typo in `base_url`, or a suite copied from a colleague, automated
   sign-ins and POSTs would go to someone else's live site. For a QA engineer at a bank, that's a
   terms-of-service problem, and maybe a legal one, for them and their employer.
2. **They get the tool approved.** Your security team will read this code before it runs anywhere near
   production. "It can't be pointed at a third party's live site by mistake, and every report says
   who authorised the test" is what gets it approved.
3. **They protect the traffic's reputation.** The traffic says what it is. If the tool becomes known for
   hitting sites that didn't agree to it, bot-defence vendors will block it for everyone.

Where a protection gets in the way of a legitimate use, there is a supported, audited way through it
(below). You shouldn't need to fork the tool to do your job.

## Can this run test this site?

A run tests one origin (scheme, host and port). That origin must be authorised in **one** of these
ways:

| Way | Who usually does it | What it covers | Proves ownership? |
|---|---|---|---|
| **DNS TXT** `_ax-launchpad.<host>` = `axl-verify=<token>` | whoever runs DNS | the host and its subdomains | yes |
| **File** `/.well-known/ax-launchpad.json` with `{"verify": "<token>"}` | whoever deploys the site | that origin; the file can also limit paths, concurrency and test windows | yes |
| **Header** `AX-Launchpad-Verify: <token>` on responses to `GET /` | whoever runs the edge (CDN, WAF, load balancer) or the app | that origin | yes |
| **Allowlist** (`axl settings set allowlist`) | an admin of your AX Launchpad | internal hosts only: private, loopback, link-local or CGNAT addresses | no, but the host isn't on the internet |
| **Attestation** (`axl attest`) | an admin of your AX Launchpad | that origin, optionally only some paths, for at most 90 days | **no**: an admin vouches for it, on the record |
| **Read-only** (`--read-only`) | anyone | any public site, page loads only (see below) | not needed |
| Loopback (`localhost`) | — | this machine, in single-user `axl run` only | not needed |

Proof (DNS, file or header) expires after 30 days and is re-checked. Run `axl verify <url>` to check
or renew it. `AXL_VERIFY_TOKEN` sets one token for your whole organisation, so every CI runner and
laptop checks the same record. It's a public identifier, not a secret.

### When the domain belongs to another team

This is the normal case in a large company. You might own sign-in, or the perimeter, or the mobile
app, while the main domain's DNS and website belong to teams with their own backlogs. Pick the first
option that fits:

1. **Test staging.** Most journey testing belongs on a staging or UAT environment. If it's
   internal, an admin allowlists it: `axl settings set allowlist '["uat.internal.example:443"]'`. No
   DNS or web team is involved.
2. **Use the header, if you run the edge.** If your team owns the CDN, WAF or load balancer, one rule
   that adds `AX-Launchpad-Verify: <token>` to responses is a change in your own system, not
   someone else's. Then run `axl verify https://www.example.com`.
3. **Attest, if nobody can publish anything in time.** An admin records who authorised the test and
   why:

   ```bash
   axl attest https://www.example.com --reason "CHG-1234, approved by the digital channels lead" --days 30
   axl attest https://www.example.com --path /login --path /help --reason "..."   # only these paths
   axl attest https://www.example.com --revoke
   ```

   It's one line, like editing the check out of the code would be. The difference is that it stays
   on the record:
   - the attestation goes in the audit log;
   - it expires (at most 90 days);
   - every report for that site says "attested by *you* on *date*: *reason* (ownership not proven)".

   When someone asks who allowed the test, the report answers. It states what the jobs actually ran
   under: each job checks the site's authorisation when it starts, so if an attestation is revoked or
   expires while a run waits, the report says so and flags the change. The paths you give with
   `--path` bound the suite's setup and teardown requests as well as the browser. If the site's owners publish the DNS
   record, file or header later, `axl verify` upgrades the target to verified.
4. **Run read-only, if you only want to watch.** No authorisation is needed (next section).

Testing production with sign-ins and submissions still needs your company's own approval, whatever
this tool says. Attestation records that approval; it doesn't replace it.

### Strict mode

An organisation that runs one shared AX Launchpad for many teams may want proof and nothing else.
Set `require_ownership_proof: true` in `axl.yaml`, or `AXL_REQUIRE_OWNERSHIP_PROOF=1`. Then:

- attestations are refused, and existing ones stop working;
- read-only runs on unverified sites are refused;
- only DNS, the file, the header, the allowlist and loopback authorise a target.

This is set in the deployment's config, not in the UI, so an admin of the tool can't turn it off
from a browser.

## Read-only mode

Read-only means the browser only loads pages. Use it on your own site with `--read-only` (or
`target: {read_only: true}` in the suite). On a site you haven't authorised, it's the only way to
run, so you can see how agents find information on sites that aren't yours.

| In a read-only run | |
|---|---|
| Page loads, links, images, scripts (GET and HEAD) | allowed |
| GET forms, such as a site search | allowed: submitting one is a page load (its fields go in the URL) |
| POST, PUT, PATCH and DELETE, including POST form submits, beacons and keepalive requests | blocked and recorded |
| WebSockets | blocked |
| Signing in: a stored session (`auth.storage_state`) or the login recipe | not used, even when the agent asks; the simulated customer refuses to sign in |
| Setup and teardown requests | not sent |
| Journeys that sign in, submit data or check a submission | skipped before they start, and listed in the plan |

Unauthorised sites also get these:

| On a site you haven't authorised | |
|---|---|
| robots.txt | respected for every request to the site, not only page loads (a script's `fetch`, an image), using the rules for `AXLaunchpad`, else `*`. Paths are compared percent-encoded (RFC 9309), and a byte-order mark is ignored. If robots.txt can't be read, every page counts as disallowed (RFC 9309). |
| Requests | one job at a time |
| Traffic label | always on, even where an admin turned labelling off. The verification and robots.txt fetches are labelled too, and a read-only run looks for proof of ownership at most once an hour (`axl verify` looks at once) |
| Admin allowlist | not applied: the site's pages can't reach allowlisted internal hosts |
| Reports | say "not verified: read-only run" |
| Agents that run code on this machine (browser-use) | skipped |

For the banking pack, 5 of the 12 journeys run read-only: site overview, savings rate, savings
disclosure, card fees and branch hours. The other 7 sign in, and some of them submit payments.

## Every protection

| Protection | What it does | Why | How to change it |
|---|---|---|---|
| Target authorisation | Runs only against an authorised origin (table above) | Accidents; approval | DNS, file, header, allowlist, attestation or read-only |
| Strict mode | Proof only: no attestation, no read-only on unverified sites | Shared deployments | `require_ownership_proof` (off by default) |
| Scope routing | Page loads and non-GET requests only to the authorised origin and paths. Setup and teardown requests only to those paths too: a journey whose requests fall outside them is skipped and listed in the run's warnings. Redirects are re-checked hop by hop. Third-party GETs only to public hosts; an allowlisted internal host is reachable as a third party only from an allowlisted internal target's pages | A page can't bounce the browser to an internal or other site | Paths and concurrency in the well-known file, or `--path` on attest |
| DNS re-check | A host that now resolves to a private address is refused at each job | DNS rebinding | Allowlist the host if that's intended |
| Read-only blocking | GET/HEAD requests only (GET forms still submit: they're page loads), no WebSockets, no sign-in | Watching without changing anything | Authorise the site and drop `--read-only` |
| robots.txt (unauthorised sites) | No request robots.txt disallows is sent: page loads, scripts, images and fetches alike | The site hasn't agreed to the test | Authorise the site |
| Traffic label | `AX-Launchpad-Run` header and an `AXLaunchpad/<version>` user-agent suffix | Your SOC and the site's bot defences can tell what it is | `identify_traffic: false` for blind tests on authorised sites only. It's a label anyone can copy: never allowlist on it alone |
| WebRTC removed | No peer connections from the page | STUN/TURN traffic would get around the routing | Not configurable |
| Requests the router can't see | SharedWorker and `fetchLater()` are removed. A beacon, keepalive fetch or tracking image a page sends while it's being left is blocked (the page's leave handlers still run). Each is recorded as blocked | Chromium sends these past the request routing: no scope, no read-only rule, no traffic label | Not configurable |
| CDP agents off | Agents that attach over the DevTools protocol (Nova Act, browser-use) don't run | The DevTools port is reachable by other processes on the machine | `allow_cdp_agents: true` on single-user machines |
| Host-code agents only on authorised sites | browser-use's model writes Python that runs on the worker. It never runs against a site you haven't authorised. A network guard lets that code reach no host, no proxy, and on loopback only the job's DevTools port, so an aligned model's site traffic goes through the browser; refused attempts are recorded. It's a guard, not a sandbox: a subprocess or native code gets round it, and the code can read the worker's secrets | A page nobody vetted could steer the code. Direct requests would skip read-only mode, scope and the traffic label | Not configurable. Editors and authorised pages can steer this code, so run such agents only in a container or VM of their own that holds only the keys their runs need ([VENDOR_AGENTS.md](VENDOR_AGENTS.md)) |
| Redaction at source | Test credentials, sensitive facts, card numbers (Luhn-checked), SSN-shaped numbers and your patterns are replaced before anything is stored or sent to a judge | Reports get attached to tickets, uploaded as CI artifacts and sent to model vendors. A stored full account or card number puts the artifact in audit scope | `sensitive: true` on facts; `redact_patterns` in `axl.yaml` |
| Screenshots | Stored as captured, not redacted | Masking images reliably isn't possible yet | Use test accounts and test data |
| Recordings | Video, Playwright trace and HAR are off by default. When a suite turns them on they're stored **unredacted**, and only editors and admins can open them, or see which files exist | A HAR holds the password typed at sign-in, and a trace holds full page snapshots | `defaults.record` in the suite; `allow_recordings: false` in `axl.yaml` turns them off everywhere |
| Viewer masking | Viewers and runners see credentials and webhook URLs masked | Least privilege inside a team | Roles |
| Roles and audit log | viewer < runner < editor < admin; every change is logged | Who did what | Not configurable |
| Budgets | Daily, per-run and per-job caps, and a cost estimate before each run | Runaway model spend | `daily_budget_usd`, `per_run_budget_usd`, the suite's `defaults.budget_usd` |
| Kill switch | Stops new jobs and cancels running ones within 15 s | Something goes wrong mid-run | Admins, in Settings or `axl kill on` / `axl kill off` |
| Judge isolation | Page text goes to the judge inside a delimited untrusted block, and a different model family judges by default | A hostile page can try to talk the judge into a pass | Prefer deterministic checks for anything that matters |
| Consumer agents | Muse, Dots, Instinct, Comet and similar apps are never scripted | Their terms forbid it, and none offers a test harness | See [VENDOR_AGENTS.md](VENDOR_AGENTS.md) |

## What these protections don't do

- **Stop someone who edits the code.** The licence allows it. A fork that removes the checks is the
  forker's responsibility.
- **Prove the person running the tool is who they say they are.** The CLI records your OS user name.
  The server records the signed-in user.
- **Make the traffic label trustworthy.** Anyone can send the same header. Signing test traffic with
  Web Bot Auth is on the roadmap.
- **Redact screenshots or recordings.** Use test data.

[SECURITY.md](SECURITY.md) has the threat model and the known residual risks.
