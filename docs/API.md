<!--
SPDX-FileCopyrightText: 2026 Rahul R
SPDX-License-Identifier: Apache-2.0
-->

# Control plane API (v1)

Base path: `/api`. JSON in and out. Every endpoint except `GET /api/health` requires
`Authorization: Bearer <token>`. Tokens have a role:

| Role | Can |
|---|---|
| `viewer` | read everything |
| `runner` | viewer + start/cancel runs |
| `editor` | runner + create/edit targets, suites, schedules |
| `admin` | editor + settings, kill switch, tokens, allowlist, audit log |

Errors: `{"detail": "<message>"}` with 400/401/403/404/409/422/429.

## Health and identity
- `GET /api/health` → `{"status":"ok","version":"0.1.0"}` (no auth)
- `GET /api/me` → `{"name":"admin","role":"admin"}`

## Dashboard

Score fields named `readiness` hold the **Agent Journey Score** (0-100; `null` when no AI agent was
measured). Run summaries also carry it as `journey_score`, the documented name; `readiness` is kept as
a deprecated alias and will be removed before 1.0.
- `GET /api/dashboard` →
```json
{
  "readiness": 72.5, "readiness_trend": [{"run_id":3,"at":"...","readiness":70.1,"suite":"demobank"}],
  "latest_runs": [RunListItem], "agents": [{"agent":"claude","readiness":81.0,"pass_rate":0.8,"runs":12}],
  "top_issues": [Issue], "budget": BudgetInfo, "kill_switch": false,
  "counts": {"targets":2,"suites":3,"schedules":1,"runs_today":4}
}
```

## Agents and packs
- `GET /api/agents` → `[{"name":"claude","adapter":"claude_cu","model":"claude-opus-5-5","available":true,"reason":null,"local":false,"fidelity":"simulated","description":"..."}]`
- `GET /api/packs` → `[{"pack":"banking","title":"...","description":"...","scenario_count":10,"facts":[{"key":"savings_apy","description":"...","example":"4.10%","sensitive":false}]}]`
- `GET /api/packs/{pack}` → full pack incl. `scenarios` (id, title, category, auth, task, expect, must_not, checks, tags, why,
  requires_facts, `writes`: why the journey counts as a write, such as "it signs in", or null when it only reads pages)
- `GET /api/demo` → `{"sites":[{"site":"bank","name":"DemoBank","pack":"banking","url":"http://127.0.0.1:8701","suite":{…}}]}`:
  the demo sites this server runs (`axl serve --with-demo`), each with a ready suite (facts and demo sign-in filled in)

## Preflight
- `POST /api/preflight` `{"url":"https://www.example.com/savings"}` → `{"url","origin","unverified","worst","findings":[{check,status,title,detail,fix}],"robots":[{agent,operator,kind,kind_label,allowed}]}`
  (runner). The same no-AI checks as `axl preflight`, under the same rules: unverified public sites are
  checked read-only (labelled, robots.txt respected) unless strict mode is on; internal hosts need the
  allowlist (403 with the reason); 409 when the kill switch is on; 429 while one of yours is running.
  Never creates a target. Audited.

## Targets
- `GET /api/targets` → `[Target]`
- `POST /api/targets` `{"name":"DemoBank","base_url":"http://localhost:8701"}` → `Target` (editor)
- `GET /api/targets/{id}` → `Target`
- `POST /api/targets/{id}/verify` → `Target`: tries the DNS TXT record, then the well-known file, then the
  `AX-Launchpad-Verify` header on `GET /` (editor)
- `POST /api/targets/{id}/attest` `{"reason":"CHG-1234, approved by …","days":30,"paths":["/help"]?}` →
  `Target` (admin). Authorises a public site without proof. `reason` is 8–300 characters and `days` is
  1–90. 422 in strict mode (`require_ownership_proof`) or for internal hosts (use the allowlist). Audited.
- `DELETE /api/targets/{id}/attest` → `Target` (admin); 409 if there is no attestation
- `POST /api/targets/{id}/inspect` `{"path":"/login"}` → `{"ok","error","url","fields":[{selector,type,label,autocomplete}],"buttons":[{selector,text,type}],"frames":[…],"guess":{"username","password","submit"},"screenshot":"data:image/png;base64,…"}`
  (runner). Loads one page of the target in the test browser (a GET, under the same scope and read-only
  rules as a run) and lists its visible form fields and buttons with a selector for each: how the guided
  setup finds sign-in fields. No model is called and nothing is stored. Audited.
- `DELETE /api/targets/{id}` (editor)

`Target`:
```json
{"id":1,"name":"DemoBank","base_url":"http://localhost:8701","origin":"http://localhost:8701",
 "verification":{"status":"verified|pending|failed|exempt|allowlisted|attested",
   "method":"dns|well_known|header|exempt|allowlist|attestation",
   "token":"axl-verify-…","verified_at":"…","expires_at":"…","message":"…",
   "instructions":{"dns":"_ax-launchpad.example.com TXT \"axl-verify=…\"","well_known":"https://…/.well-known/ax-launchpad.json → {\"verify\":\"…\"}",
     "header":"AX-Launchpad-Verify: …","attest":"axl attest … (empty in strict mode)","read_only":"run with --read-only … (empty in strict mode)"},
   "authorization":"DNS TXT record (ownership proven)",
   "attestation":{"by":"admin","reason":"…","at":"…","expires":"…"}|null,
   "strict":false},
 "scope":{"allowed_paths":["/"],"max_concurrency":2,"test_windows":[]},
 "created_at":"…"}
```

## Suites
- `GET /api/suites` → `[{"id":1,"name":"demobank-core","target_id":1,"target":"http://localhost:8701","packs":["banking"],"agents":["claude"],"scenario_count":10,"updated_at":"…","last_run":RunListItem|null}]`
- `POST /api/suites` → create. Either `{"yaml":"<suite yaml>"}` or the quick form
  `{"name":"demobank-core","target_id":1,"packs":["banking"],"agents":["claude","local-dom"],"facts":{"savings_apy":"4.10%"},"runs":3}` → `Suite` (editor)
- `GET /api/suites/{id}` → `{"id":1,"name":"…","yaml":"…","target_id":1,"resolved":{"scenarios":[…],"warnings":[…]},"estimate":Estimate}`
- `PUT /api/suites/{id}` `{"yaml":"…"}` → `Suite` (editor)
- `DELETE /api/suites/{id}` (editor)
- `POST /api/suites/validate` `{"yaml":"…"}` → `{"valid":true,"errors":[],"warnings":[],"scenarios":[…],"skipped":[…],"credentials":{…},"estimate":Estimate}`.
  Each scenario has `writes` (as in packs) and `skip` (why this suite would skip it: a read-only run, or no
  sign-in recipe; null if it runs). `skipped` lists journeys left out for missing facts
  (`[{"id","missing_facts":[…]}]`). `credentials` says whether each sign-in credential can be used on
  this server, never its value: `set`, `missing`, `not_allowed` (outside `secret_env_allowlist`),
  `literal` or `unchecked` (Vault isn't contacted).
- `POST /api/suites/test-login` `{"yaml":"…"}` → `{"ok","error","url","screenshot"}` (editor). Runs the
  suite's sign-in recipe once with its test credentials in the test browser and returns a screenshot of
  the result. It signs in, so the target must be authorised (proof, allowlist or attestation: 403
  otherwise). Editors and admins only, because the screenshot shows the signed-in test account. Nothing
  is stored. Audited.

`Estimate`: `{"jobs":30,"est_cost_usd":4.2,"est_minutes":12,"budget_remaining_usd":7.5,"within_budget":true}`

## Runs
- `GET /api/runs?suite_id=&limit=50` → `[RunListItem]`
  `RunListItem`: `{"id":7,"suite":"demobank-core","suite_id":1,"status":"running","trigger":"ui","created_by":"admin","created_at":"…","finished_at":null,"readiness":null,"progress":{"done":4,"total":30},"cost_usd":0.4,"gate_passed":null}`
- `POST /api/runs` `{"suite_id":1,"agents":["claude"]?,"runs":1?,"scenarios":["find-savings-rate"]?}` → `RunListItem` (runner). 409 if kill switch on, 429 if budget exhausted.
- `GET /api/runs/{id}` → `{"run":RunListItem,"summary":RunSummary|null,"jobs":[JobListItem]}`
  `JobListItem`: `{"id":11,"scenario_id":"pay-bill","agent":"claude","repetition":1,"status":"passed","outcome":"completed","failure_class":null,"steps":12,"duration_s":44.1,"cost_usd":0.12,"needs_review":false}`
- `POST /api/runs/{id}/cancel` (runner)
- `GET /api/jobs/{id}` → `JobResult` (see `src/axlaunchpad/models.py`). `recordings` is always `[]` for
  viewers and runners.
- `GET /api/jobs/{id}/recordings` → `[{"name":"trace.zip","kind":"trace","label":"…","how_to_open":"…","bytes":123,"url":"…"}]`
  (editor). Each `url` is a 15-minute signed download link, minted only for editors and admins. Listing
  the links is audited.
- `GET /api/runs/{id}/report-link` → `{"url": "/api/runs/{id}/report?exp=…&sig=…"}`: a 15-minute signed link
- `GET /api/runs/{id}/report` → HTML report (text/html). Bearer token **or** a signed link. Served with CSP
  `sandbox` (opaque origin, no script). The UI opens the signed link in a new tab.
- `GET /api/runs/{id}/report.json` → `RunSummary`
- `GET /api/runs/{id}/junit.xml`, `GET /api/runs/{id}/summary.md`
- `GET /api/evidence/{run_id}/{job_id}/{file}` → an evidence file. Needs auth: a bearer token, or a signed
  link from a report (the UI fetches with the token and uses blob URLs).
  - Recordings (`video.webm`, `trace.zip`, `network.har`) are stored unredacted, so they open only for an
    editor's or admin's token, or a `recording/`-scoped signed link from `/recordings`. Everyone else
    gets 403, and a screenshot-scoped link from a masked report never opens one.
  - Recordings are served as attachments with `Cache-Control: private, no-store`, and each download is
    audited.

## Schedules
- `GET /api/schedules` → `[{"id":1,"suite_id":1,"suite":"demobank-core","cron":"0 2 * * *","enabled":true,"next_run_at":"…","last_run_at":null,"alert_webhook":"https://hooks…","alert_on":"regression|gate_fail|always"}]`
- `POST /api/schedules` `{"suite_id":1,"cron":"0 2 * * *","alert_webhook":null,"alert_on":"gate_fail"}` (editor)
- `PUT /api/schedules/{id}` same body + `enabled` (editor); `DELETE /api/schedules/{id}` (editor)

## Settings, budget, kill switch
- `GET /api/settings` → `{"daily_budget_usd":10,"per_run_budget_usd":5,"data_mode":"standard|local_only","identify_traffic":true,"judge_model":"auto","judge_authority":"auto|decisive|advisory","kill_switch":false,"allowlist":["staging.internal","*.corp.example","127.0.0.1:8701"],"default_agents":["claude"]}`. Allowlist entries: `host`, `*.domain` or `host:port`. In server mode, loopback targets need a `host:port` entry.
- `PUT /api/settings` partial body (admin)
- `POST /api/kill-switch` `{"enabled":true}` (admin) — stops new jobs and aborts running ones
- `GET /api/budget` → `BudgetInfo` `{"daily_cap_usd":10,"spent_today_usd":2.31,"remaining_usd":7.69,"history":[{"day":"2026-12-27","usd":2.31}]}`

## First run (no token)
- `GET /api/setup` → `{"needs_setup":true}` while the server has no admin.
- `POST /api/setup/claim` `{"code":"…","name":"Priya Shah"}` with header `X-AXL-Client: ui` → `{"id":1,"token":"axl_…","name":"Priya Shah","role":"admin"}`.
  The code comes from the link `axl serve` prints (or `axl setup-link`). 403 for a wrong, used or expired code;
  409 once an admin exists; 429 after too many wrong codes.

## Connections: model keys and test logins (admin)
- `GET /api/connections` → `{"models":[{"provider":"openai","label":"OpenAI","env":"OPENAI_API_KEY","status":"saved|environment|cli|missing","available":true,"reason":null}],"ollama":{"label":"Ollama (local)","base_url":"http://localhost:11434","available":false,"reason":"…"},"logins":[{"name":"AXL_TEST_USERNAME","status":"saved|environment"}],"login_patterns":["AXL_TEST_*","AXL_CRED_*"],"data_mode":"standard","separate_workers":false}`. Values are never returned.
- `PUT /api/connections/{NAME}` `{"value":"…"}` → the same body as GET. 422 if the name isn't a model key or an allowed test-login name, or it is set in the server's environment.
- `DELETE /api/connections/{NAME}` → the same body; 404 if nothing is saved under that name.
- `POST /api/connections/check` `{"provider":"anthropic|openai|gemini|ollama"}` → `{"provider":"openai","ok":true,"message":"Connected: …"}`. Lists the provider's models (free); never echoes the provider's reply.

## Tokens and audit (admin)
- `GET /api/tokens` → `[{"id":1,"name":"ci","role":"runner","created_at":"…","last_used_at":"…","revoked":false}]`
- `POST /api/tokens` `{"name":"ci","role":"runner"}` → `{"id":2,"token":"axl_…"}` (shown once)
- `DELETE /api/tokens/{id}` → revoke
- `GET /api/audit?limit=100` → `[{"id":1,"at":"…","actor":"admin","action":"run.start","object_type":"run","object_id":"7","details":{}}]`

## Limits and errors

- Requests with a body need a bearer token, or they are rejected before the body is read (401). The one
  exception is `POST /api/setup/claim`, which needs the `X-AXL-Client` header instead.
  Bodies over 1 MB are rejected with 413, chunked uploads included.
- `POST /api/runs` returns 403 for an unverified target (the detail includes DNS and file
  instructions), 409 when the kill switch is on, and 429 when today's budget is spent.
- Viewers and runners see literal suite credentials and schedule webhook URLs masked.

