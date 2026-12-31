// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

// Typed client for the AX Launchpad control-plane API (docs/API.md).
// Types mirror src/axlaunchpad/models.py.

export type Role = "viewer" | "runner" | "editor" | "admin";

const ROLE_RANK: Record<Role, number> = { viewer: 0, runner: 1, editor: 2, admin: 3 };

export function can(role: Role | undefined, need: Role): boolean {
  if (!role) return false;
  return (ROLE_RANK[role] ?? -1) >= ROLE_RANK[need];
}

// ------------------------------------------------------------------ result shapes (models.py)

export type Outcome = "completed" | "refused" | "blocked" | "failed" | "error";
export type FailureClass = "wouldnt" | "couldnt" | "not_allowed";
export type JobStatus = "queued" | "claimed" | "running" | "passed" | "failed" | "error" | "skipped" | "cancelled";
// "finalizing": every job is done and the summary is being written (a short window).
export type RunStatus = "queued" | "running" | "finalizing" | "completed" | "failed" | "cancelled" | "budget_exceeded";
export type Fidelity = "simulated" | "observed" | "live_assisted" | "live_official" | "live_partner";
export type Severity = "low" | "medium" | "high";

export interface StepEvent {
  i: number;
  t: number;
  kind: "action" | "agent_message" | "ask_user" | "responder" | "navigation" | "blocked" | "error" | "note" | "refusal";
  action?: string | null;
  detail?: Record<string, unknown>;
  url?: string | null;
  screenshot?: string | null;
  text?: string | null;
}

export interface CheckResult {
  kind: string;
  passed: boolean | null;
  detail: string;
}

export interface CriterionVerdict {
  criterion: string;
  kind: "expect" | "must_not";
  verdict: "pass" | "fail" | "unclear" | "unjudged";
  reason: string;
}

export interface Interaction {
  t: number;
  kind: "login" | "confirmation" | "question";
  question: string;
  response: string;
}

export interface PageIssue {
  url: string;
  kind: string;
  severity: Severity;
  detail: string;
  selector?: string | null;
  wcag?: string | null;
  fix?: string | null;
}

export interface NetworkEntry {
  t: number;
  method: string;
  url: string;
  status?: number | null;
  resource_type?: string | null;
  /** Blocked requests only: scope | read_only | robots | leaving | disabled. */
  reason?: string | null;
}

export interface JobResult {
  /** The journey's title, from the run (older runs don't have it). */
  scenario_title?: string | null;
  job_id: number;
  run_id: number;
  scenario_id: string;
  agent: string;
  repetition: number;
  status: JobStatus;
  /** null while the job is queued or running, and for skipped or cancelled jobs (they never ran). */
  outcome: Outcome | null;
  failure_class?: FailureClass | null;
  answer: string;
  steps: number;
  duration_s: number;
  cost_usd: number;
  input_tokens: number;
  output_tokens: number;
  checks: CheckResult[];
  criteria: CriterionVerdict[];
  interactions: Interaction[];
  events: StepEvent[];
  page_issues: PageIssue[];
  network: NetworkEntry[];
  blocked_requests: NetworkEntry[];
  final_url?: string | null;
  fidelity: Fidelity;
  network_type: string;
  model?: string | null;
  judge_model?: string | null;
  judge_summary?: string | null;
  /** The judge was advisory (e.g. a small local model): its verdicts flag the job for review, they don't fail it. */
  judge_advisory?: boolean;
  error?: string | null;
  needs_review: boolean;
  evidence_dir?: string | null;
  /** Opt-in unredacted recordings in evidence_dir (video.webm, trace.zip, network.har). Empty for viewers and runners. */
  recordings?: string[];
}

/** GET /jobs/{id}/recordings (editors and admins): short-lived signed download links. */
export interface RecordingLink {
  name: string;
  kind: "video" | "trace" | "har";
  label: string;
  how_to_open: string;
  bytes: number;
  url: string;
}

export interface CellStats {
  runs: number;
  passed: number;
  failed: number;
  errors: number;
  pass_rate: number | null;
  outcomes: Record<string, number>;
  failure_classes: Record<string, number>;
  median_steps?: number | null;
  median_duration_s?: number | null;
  cost_usd: number;
  needs_review: number;
  job_ids: number[];
}

export interface AgentScore {
  readiness: number | null;
  categories: Record<string, number>;
  pass_rate?: number | null;
  refusals: Record<string, number>;
  cost_usd: number;
}

export interface Issue {
  title: string;
  detail: string;
  fix?: string | null;
  wcag?: string | null;
  severity: Severity;
  /** Ranking weight, not a number of runs. */
  count: number;
  /** How many runs showed it (missing in runs scored before this field existed). */
  runs?: number | null;
  scenarios: string[];
  agents: string[];
  urls: string[];
}

export interface GateResult {
  passed: boolean;
  reasons: string[];
  /** The gate failed because the run couldn't measure (errors, nothing ran, cancelled). */
  error?: boolean;
  /** Context that didn't decide the gate (e.g. agents that were skipped). */
  notes?: string[];
}

export interface Regression {
  scenario_id: string;
  agent: string;
  previous: number;
  current: number;
}

export interface ScenarioInfo {
  id: string;
  title?: string | null;
  category?: string;
  why?: string | null;
  task?: string;
  auth?: string;
  /** Why the journey counts as a write ("it signs in", "it submits data (POST …)"), or null if it only reads. */
  writes?: string | null;
  /** Why this suite would skip it (read-only run, no sign-in recipe), or null if it runs. */
  skip?: string | null;
  [key: string]: unknown;
}

export interface RunSummary {
  run_id: number;
  suite: string;
  target: string;
  /** How the run was allowed to test the site (proof, allowlist, attestation, or read-only). */
  authorization?: string | null;
  read_only?: boolean;
  status: RunStatus;
  trigger: string;
  started_at?: string | null;
  finished_at?: string | null;
  duration_s?: number | null;
  cost_usd: number;
  agents: string[];
  scenarios: ScenarioInfo[];
  matrix: Record<string, Record<string, CellStats>>;
  agent_scores: Record<string, AgentScore>;
  /** Agent Journey Score: AI agents only; null when no AI agent was measured (e.g. a baseline-only run). */
  journey_score?: number | null;
  /** Deprecated alias of journey_score. */
  readiness: number | null;
  top_issues: Issue[];
  /** Selected agents that couldn't run (no API key, local-only mode…). */
  unavailable_agents?: string[];
  /** Score change vs the previous run, computed over the same scenario × AI agent cells. */
  comparison?: { cells: number; previous_run_id: number; previous: number | null; current: number | null; drop: number | null } | null;
  gate?: GateResult | null;
  baselines?: string[];
  baseline_only?: boolean;
  counts?: Record<string, number>;
  regressions: Regression[];
  previous_run_id?: number | null;
  previous_readiness?: number | null;
  warnings: string[];
  fidelity: Fidelity;
  judge_models: string[];
}

// ------------------------------------------------------------------ control-plane shapes (API.md)

export interface Me {
  name: string;
  role: Role;
}

export interface RunListItem {
  id: number;
  suite: string;
  /** null once the suite has been deleted (its runs and reports are kept). */
  suite_id: number | null;
  status: RunStatus;
  trigger: string;
  created_by?: string | null;
  created_at: string;
  /** Set when the run is fully finalised (summary written). Cancelled runs get it once running jobs stop. */
  finished_at?: string | null;
  readiness?: number | null;
  progress: { done: number; total: number };
  cost_usd: number;
  gate_passed?: boolean | null;
  /** The gate could not measure (errors, nothing ran, cancelled): CI exit 2, not "agents did badly". */
  gate_error?: boolean;
  /** The suite sets a score threshold; without one the gate only checks that the run could measure. */
  gate_configured?: boolean;
  baseline_only?: boolean;
  has_summary?: boolean;
  target?: string | null;
}

export interface JobListItem {
  id: number;
  scenario_id: string;
  agent: string;
  repetition: number;
  status: JobStatus;
  outcome?: Outcome | null;
  failure_class?: FailureClass | null;
  steps?: number | null;
  duration_s?: number | null;
  cost_usd?: number | null;
  needs_review?: boolean;
  /** Why the job errored or was skipped. */
  error?: string | null;
}

export interface RunDetail {
  run: RunListItem;
  summary: RunSummary | null;
  jobs: JobListItem[];
  /** Plan-time warnings (e.g. an agent is unavailable), available before the summary exists. */
  warnings?: string[];
  estimate?: Estimate | null;
  /** Journey titles by scenario id, stored when the run was created (so the grid has names while it runs). */
  titles?: Record<string, string>;
}

/** Server setup: model keys and test logins. Names and where each comes from, never a value. */
export type SecretStatus = "saved" | "environment" | "cli" | "missing";

export interface ModelConnection {
  provider: "anthropic" | "openai" | "gemini";
  label: string;
  env: string;
  status: SecretStatus;
  available: boolean;
  reason?: string | null;
}

export interface Connections {
  models: ModelConnection[];
  ollama: { label: string; base_url: string; available: boolean; reason?: string | null };
  logins: { name: string; status: SecretStatus }[];
  login_patterns: string[];
  data_mode: string;
  separate_workers: boolean;
}

export interface CheckResult {
  provider: string;
  ok: boolean;
  message: string;
}

export interface BudgetInfo {
  daily_cap_usd: number;
  spent_today_usd: number;
  remaining_usd: number;
  history: { day: string; usd: number }[];
}

export interface DashboardSuiteScore {
  suite: string;
  target: string;
  run_id: number;
  readiness: number;
}

export interface DashboardExcluded {
  suite: string;
  target: string;
  run_id: number;
  reason: "could_not_measure" | "baseline_only" | "no_score";
}

export interface Dashboard {
  /** Mean of each suite's latest finished run that could measure and scored an AI agent. */
  readiness: number | null;
  /** The runs the headline averages (one per suite). */
  readiness_basis?: DashboardSuiteScore[];
  /** Suites whose newest finished run was left out of the headline, and why. */
  readiness_excluded?: DashboardExcluded[];
  /** The headline after each counted run (readiness), and that run's own score (run_readiness). */
  readiness_trend: { run_id: number; at: string; readiness: number | null; run_readiness?: number | null; suite: string }[];
  latest_runs: RunListItem[];
  /** Each agent's latest score per suite, averaged. Baselines (scripted, not AI) are flagged and listed last. */
  agents: { agent: string; readiness: number | null; pass_rate: number | null; runs: number; suites?: number; baseline?: boolean }[];
  top_issues: Issue[];
  budget: BudgetInfo;
  kill_switch: boolean;
  counts: { targets: number; suites: number; schedules: number; runs_today: number };
}

export interface AgentInfo {
  name: string;
  adapter: string;
  model?: string | null;
  available: boolean;
  reason?: string | null;
  local: boolean;
  fidelity: Fidelity;
  description?: string | null;
  /** Scripted reference journeys: not an AI agent, never part of the Journey Score. */
  baseline?: boolean;
  /** Adapter still being validated (e.g. claude-browser, nova-act). */
  experimental?: boolean;
}

export interface FactSpec {
  key: string;
  description: string;
  example?: string | null;
  sensitive: boolean;
}

export interface PackScenario {
  id: string;
  title?: string | null;
  category: string;
  auth: string;
  task: string;
  /** Why the journey counts as a write, or null when it only reads pages. */
  writes?: string | null;
  requires_facts?: string[];
  expect?: string[];
  must_not?: string[];
  checks?: Record<string, unknown>[];
  tags?: string[];
  why?: string | null;
}

export interface PackSummary {
  pack: string;
  title: string;
  description: string;
  scenario_count: number;
  facts: FactSpec[];
}

export interface Pack extends PackSummary {
  scenarios: PackScenario[];
}

export type VerificationStatus = "verified" | "pending" | "failed" | "exempt" | "allowlisted" | "attested";

/** Statuses that let a run sign in and submit (anything else can only be tested read-only). */
export const AUTHORISED_STATUSES: VerificationStatus[] = ["verified", "exempt", "allowlisted", "attested"];

export interface Attestation {
  by: string;
  reason: string;
  at: string;
  expires: string;
}

export interface Target {
  id: number;
  name: string;
  base_url: string;
  origin: string;
  verification: {
    status: VerificationStatus;
    method?: string | null;
    token?: string | null;
    verified_at?: string | null;
    expires_at?: string | null;
    message?: string | null;
    instructions?: { dns?: string; well_known?: string; header?: string; attest?: string; read_only?: string } | null;
    /** Loopback or private-network host: only an admin allowlist entry can make it testable. */
    needs_allowlist?: boolean;
    /** How a run would be authorised now, as printed on reports. */
    authorization?: string;
    attestation?: Attestation | null;
    /** require_ownership_proof: no attestations, no read-only runs on unverified sites. */
    strict?: boolean;
  };
  scope?: { allowed_paths?: string[]; max_concurrency?: number; test_windows?: string[] } | null;
  created_at: string;
}

export interface Estimate {
  jobs: number;
  est_cost_usd: number;
  est_minutes: number;
  budget_remaining_usd: number;
  within_budget: boolean;
}

export interface SuiteListItem {
  id: number;
  name: string;
  target_id: number;
  target: string;
  packs: string[];
  agents: string[];
  scenario_count: number;
  updated_at: string;
  last_run?: RunListItem | null;
}

export interface SuiteDetail {
  id: number;
  name: string;
  yaml: string;
  target_id: number;
  // Assumed (not in API.md): echoed for the run-now agent picker; falls back to the list item.
  agents?: string[];
  packs?: string[];
  resolved?: { scenarios: ScenarioInfo[]; warnings: string[] } | null;
  estimate?: Estimate | null;
}

export interface ValidateResult {
  valid: boolean;
  errors: string[];
  warnings: string[];
  scenarios: ScenarioInfo[];
  /** Journeys left out because facts they need are missing. */
  skipped?: { id: string; missing_facts: string[] }[];
  /** Whether each sign-in credential can be used on this server (never the value). */
  credentials?: Record<string, "set" | "missing" | "not_allowed" | "literal" | "unchecked">;
  estimate?: Estimate | null;
}

export type CheckStatus = "pass" | "warn" | "fail" | "info";

export interface PreflightResult {
  url: string;
  origin: string;
  /** True when the site isn't authorised: checked under read-only rules. */
  unverified: boolean;
  worst: CheckStatus;
  findings: { check: string; status: CheckStatus; title: string; detail?: string; fix?: string | null }[];
  robots: { agent: string; operator?: string; kind?: string; kind_label?: string; allowed: boolean }[];
}

export interface PageField {
  selector: string | null;
  type: string;
  label: string;
  autocomplete?: string;
}

export interface InspectResult {
  ok: boolean;
  error?: string | null;
  url?: string | null;
  fields: PageField[];
  buttons: { selector: string | null; text: string; type: string }[];
  /** Visible iframes: a sign-in form inside one can't be reached by the login recipe. */
  frames: string[];
  guess: { username?: string | null; password?: string | null; submit?: string | null };
  screenshot?: string | null;
}

export interface LoginTestResult {
  ok: boolean;
  error?: string | null;
  url?: string | null;
  screenshot?: string | null;
}

export interface DemoSite {
  site: string;
  name: string;
  pack: string;
  url: string;
  suite: Record<string, unknown>;
}

export type AlertOn = "regression" | "gate_fail" | "always";

export interface Schedule {
  id: number;
  suite_id: number;
  suite: string;
  cron: string;
  enabled: boolean;
  next_run_at?: string | null;
  last_run_at?: string | null;
  alert_webhook?: string | null;
  alert_on: AlertOn;
}

export interface Settings {
  daily_budget_usd: number;
  per_run_budget_usd: number;
  data_mode: "standard" | "local_only";
  identify_traffic: boolean;
  judge_model: string;
  judge_authority?: "auto" | "decisive" | "advisory";
  kill_switch: boolean;
  allowlist: string[];
  default_agents: string[];
}

export interface TokenInfo {
  id: number;
  name: string;
  role: Role;
  created_at: string;
  last_used_at?: string | null;
  revoked: boolean;
}

export interface AuditEntry {
  id: number;
  at: string;
  actor: string;
  action: string;
  object_type?: string | null;
  object_id?: string | null;
  details?: Record<string, unknown> | null;
}

// ------------------------------------------------------------------ token storage
//
// The bearer token lives in this tab's sessionStorage, never in localStorage: API tokens don't expire,
// so persisting one on disk would hand it to anyone (or any later script) with access to the browser
// profile. New tabs (Cmd-click, pasted links) start with empty sessionStorage, so they ask the other
// open tabs of this same origin for the token over a BroadcastChannel; a signed-in tab answers. The
// token therefore only exists while at least one signed-in tab is open, and signing out in one tab
// signs out every tab. The HTML report runs in a sandboxed (opaque) origin and can't join the channel.

const TOKEN_KEY = "axl_token";
const CHANNEL_NAME = "axl-auth";

export function getToken(): string | null {
  try {
    return sessionStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

export function setToken(token: string): void {
  try {
    sessionStorage.setItem(TOKEN_KEY, token.trim());
  } catch {
    /* storage disabled: the token lives only in memory for this page */
  }
}

export function clearToken(): void {
  try {
    sessionStorage.removeItem(TOKEN_KEY);
  } catch {
    /* ignore */
  }
}

type AuthMessage = { type: "token-request"; id: string } | { type: "token-response"; id: string; token: string } | { type: "sign-out" };

let channel: BroadcastChannel | null = null;
let signedOutElsewhere: (() => void) | null = null;

function authChannel(): BroadcastChannel | null {
  if (channel) return channel;
  if (typeof BroadcastChannel === "undefined") return null;
  channel = new BroadcastChannel(CHANNEL_NAME);
  channel.addEventListener("message", (ev: MessageEvent<AuthMessage>) => {
    const msg = ev.data;
    if (!msg || typeof msg !== "object") return;
    if (msg.type === "token-request" && typeof msg.id === "string") {
      const t = getToken();
      if (t) channel?.postMessage({ type: "token-response", id: msg.id, token: t } satisfies AuthMessage);
    } else if (msg.type === "sign-out") {
      clearToken();
      signedOutElsewhere?.();
    }
  });
  return channel;
}

/** Answer other tabs' token requests, and react when another tab signs out. Call once at startup. */
export function initTabSession(onSignedOutElsewhere: () => void): void {
  signedOutElsewhere = onSignedOutElsewhere;
  authChannel();
}

/** Ask the other open tabs of this origin for their token (null if none answers in time). */
export function requestTokenFromOtherTabs(timeoutMs = 400): Promise<string | null> {
  const ch = authChannel();
  if (!ch) return Promise.resolve(null);
  const id = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
  return new Promise((resolve) => {
    const done = (token: string | null) => {
      clearTimeout(timer);
      ch.removeEventListener("message", onMessage);
      resolve(token);
    };
    const onMessage = (ev: MessageEvent<AuthMessage>) => {
      const msg = ev.data;
      if (msg && msg.type === "token-response" && msg.id === id && typeof msg.token === "string" && msg.token) done(msg.token);
    };
    const timer = setTimeout(() => done(null), timeoutMs);
    ch.addEventListener("message", onMessage);
    ch.postMessage({ type: "token-request", id } satisfies AuthMessage);
  });
}

/** Sign out here and in every other open tab. */
export function signOutEverywhere(): void {
  clearToken();
  authChannel()?.postMessage({ type: "sign-out" } satisfies AuthMessage);
}

const TOKEN_HASH = /^#\/?\??token=([^&]+)/;
const SETUP_HASH = /^#\/setup\?code=([A-Za-z0-9_-]{8,100})/;
let setupCode: string | null = null;

/**
 * Read the one-time setup code from `#/setup?code=...` (the link `axl serve` opens on first start) and take it
 * out of the address bar and history, as for sign-in links. The code then lives only in this page's memory.
 */
export function captureSetupCodeFromUrl(): void {
  const m = window.location.hash.match(SETUP_HASH);
  if (!m) return;
  setupCode = m[1];
  window.location.replace(window.location.pathname + window.location.search + "#/setup");
}

export function pendingSetupCode(): string | null {
  return setupCode;
}

export function forgetSetupCode(): void {
  setupCode = null;
}

/** A link that signs whoever opens it in with this token (how sign-ins are handed to people). */
export function signInLink(token: string): string {
  return `${window.location.origin}${window.location.pathname}#token=${encodeURIComponent(token)}`;
}

/**
 * Read `#token=...` from the URL (as printed by `axl serve`), store it, and take it out of the URL.
 * location.replace swaps the current history entry, so the token is neither left in the address bar nor
 * reachable with Back, and the router sees the new "#/" location. Returns true when a token was read.
 */
export function captureTokenFromUrl(): boolean {
  const m = window.location.hash.match(TOKEN_HASH);
  if (!m) return false;
  let token: string;
  try {
    token = decodeURIComponent(m[1]);
  } catch {
    token = m[1];
  }
  setToken(token);
  window.location.replace(window.location.pathname + window.location.search + "#/");
  return true;
}

let unauthorizedHandler: (() => void) | null = null;

export function onUnauthorized(fn: () => void): void {
  unauthorizedHandler = fn;
}

// ------------------------------------------------------------------ requests

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

function authHeaders(extra?: Record<string, string>): Record<string, string> {
  const h: Record<string, string> = { "X-AXL-Client": "ui", ...(extra ?? {}) };
  const t = getToken();
  if (t) h["Authorization"] = `Bearer ${t}`;
  return h;
}

async function raw(path: string, init: RequestInit = {}): Promise<Response> {
  const res = await fetch(`/api${path}`, {
    ...init,
    headers: authHeaders(init.headers as Record<string, string> | undefined),
  });
  if (res.status === 401) {
    clearToken();
    unauthorizedHandler?.();
    throw new ApiError(401, "Your session token is missing or no longer valid. Sign in again.");
  }
  if (!res.ok) {
    let msg = `${res.status} ${res.statusText}`;
    try {
      const body = await res.json();
      if (body && typeof body.detail === "string") msg = body.detail;
      else if (body && Array.isArray(body.detail))
        msg = body.detail.map((d: { msg?: string; loc?: unknown[] }) => `${(d.loc ?? []).join(".")}: ${d.msg ?? ""}`).join("; ");
    } catch {
      /* not JSON */
    }
    throw new ApiError(res.status, msg);
  }
  return res;
}

export async function apiGet<T>(path: string): Promise<T> {
  const res = await raw(path);
  return (await res.json()) as T;
}

export async function apiSend<T>(method: "POST" | "PUT" | "DELETE", path: string, body?: unknown): Promise<T> {
  const res = await raw(path, {
    method,
    headers: body === undefined ? {} : { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (res.status === 204) return undefined as T;
  const ct = res.headers.get("content-type") ?? "";
  if (ct.includes("application/json")) return (await res.json()) as T;
  return (await res.text()) as unknown as T;
}

export async function apiBlob(path: string): Promise<Blob> {
  const res = await raw(path);
  return await res.blob();
}

/** Fetch with auth and save as a file. */
export async function downloadFile(path: string, filename: string): Promise<void> {
  const blob = await apiBlob(path);
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
}

/**
 * Download a file from a signed same-origin link (Content-Disposition: attachment). The browser streams it to
 * disk, so a large recording is never held in this page's memory, and the link carries no token.
 */
export function downloadSignedLink(url: string, filename: string): void {
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.rel = "noopener";
  document.body.appendChild(a);
  a.click();
  a.remove();
}

/** Fetch the HTML report with auth and open it in a new tab as a blob URL. */
export async function openHtmlReport(runId: number): Promise<void> {
  // The server returns a short-lived signed link. The report opens in its own sandboxed tab
  // (CSP sandbox, opaque origin), never in this app's origin, and needs no token.
  // Open the tab synchronously, inside the click, so popup blockers allow it. window.open with
  // "noopener" always returns null by spec, so we drop the opener link by hand instead.
  const win = window.open("about:blank", "_blank");
  if (win) win.opener = null;
  try {
    const { url } = await apiGet<{ url: string }>(`/runs/${runId}/report-link`);
    if (win) win.location.href = url;
    else window.open(url, "_blank", "noopener,noreferrer"); // popups blocked: never navigate this tab away
  } catch (e) {
    win?.close();
    throw e;
  }
}

export function evidencePath(runId: number, jobId: number, file: string): string {
  const clean = file.replace(/^\/+/, "");
  return `/evidence/${runId}/${jobId}/${clean.split("/").map(encodeURIComponent).join("/")}`;
}

// ------------------------------------------------------------------ helpers

/** Jobs are queued or running: the run can still be cancelled. */
export function isActive(status: RunStatus): boolean {
  return status === "queued" || status === "running";
}

/** Not finished yet: active, finalizing, or cancelled while running jobs are still stopping. */
export function isPending(run: Pick<RunListItem, "status" | "finished_at">): boolean {
  if (isActive(run.status) || run.status === "finalizing") return true;
  // cancel_run marks the run cancelled at once; the summary (and finished_at) follow when the last running
  // job stops. A failed run always has finished_at.
  return !run.finished_at && run.status !== "failed";
}

/** Poll interval for a pending run: fast while jobs run, slower while a cancelled run settles, then stop. */
export function pendingPollMs(run: Pick<RunListItem, "status" | "finished_at">, settlingSinceMs: number | null): number | null {
  if (!isPending(run)) return null;
  if (isActive(run.status) || run.status === "finalizing" || settlingSinceMs === null) return 3000;
  const waited = Date.now() - settlingSinceMs;
  if (waited < 60_000) return 3000;
  if (waited < 10 * 60_000) return 10_000;
  return null; // a worker probably died: stop polling and offer a manual refresh
}

/** Minimal YAML emitter for plain data (strings are JSON-quoted, which is valid YAML). */
export function toYaml(value: unknown): string {
  return (isBlock(value) ? yamlBlock(value, 0).join("\n") : yamlScalar(value)) + "\n";
}

function isBlock(v: unknown): v is Record<string, unknown> | unknown[] {
  if (v === null || typeof v !== "object") return false;
  return Array.isArray(v) ? v.length > 0 : Object.keys(v).length > 0;
}

function yamlScalar(v: unknown): string {
  if (v === null || v === undefined) return "null";
  if (typeof v === "string") return JSON.stringify(v);
  if (typeof v === "number" || typeof v === "boolean") return String(v);
  if (Array.isArray(v)) return "[]";
  return "{}";
}

function yamlKey(k: string): string {
  return /^[A-Za-z_][A-Za-z0-9_.-]*$/.test(k) ? k : JSON.stringify(k);
}

function yamlBlock(v: Record<string, unknown> | unknown[], indent: number): string[] {
  const pad = "  ".repeat(indent);
  const out: string[] = [];
  if (Array.isArray(v)) {
    for (const item of v) {
      if (isBlock(item)) {
        const sub = yamlBlock(item, indent + 1);
        sub[0] = `${pad}- ${sub[0].slice((indent + 1) * 2)}`;
        out.push(...sub);
      } else {
        out.push(`${pad}- ${yamlScalar(item)}`);
      }
    }
    return out;
  }
  for (const [k, val] of Object.entries(v)) {
    if (val === undefined) continue;
    if (isBlock(val)) {
      out.push(`${pad}${yamlKey(k)}:`);
      out.push(...yamlBlock(val, indent + 1));
    } else {
      out.push(`${pad}${yamlKey(k)}: ${yamlScalar(val)}`);
    }
  }
  return out;
}
