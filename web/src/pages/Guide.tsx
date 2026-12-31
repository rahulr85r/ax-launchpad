// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { useEffect, useMemo, useRef, useState, type ReactNode, type RefObject } from "react";
import { Link } from "react-router-dom";
import {
  AUTHORISED_STATUSES,
  ApiError,
  apiGet,
  apiSend,
  toYaml,
  type AgentInfo,
  type DemoSite,
  type FactSpec,
  type InspectResult,
  type LoginTestResult,
  type Pack,
  type PackScenario,
  type PackSummary,
  type PreflightResult,
  type Connections,
  type Settings,
  type Target,
  type ValidateResult,
} from "../api";
import { ModelRow, SecretForm } from "../components/connections";
import { notifySettingsChanged, useAction, useApi, useCan, useDocumentTitle, type ApiState } from "../hooks";
import {
  Alert,
  Badge,
  CATEGORY_LABEL,
  CopyButton,
  ErrorBox,
  ExperimentalBadge,
  FAILURE_CLASS,
  Loading,
  Meter,
  PageHeader,
  fmtUsd,
} from "../components/ui";

/* The guided setup: one screen per decision, in plain words, so a product owner or QA lead can go from
   "nothing" to a running test without the command line. Everything it creates is an ordinary target,
   suite and run, so engineers can take over in YAML at any point. */

type PathKind = "demo" | "readonly" | "full";
type StepId = "path" | "agents" | "demo" | "site" | "permission" | "journeys" | "facts" | "signin" | "plan" | "start";

const STEP_INFO: Record<StepId, { title: string; who: string }> = {
  path: { title: "What to test", who: "You" },
  agents: { title: "AI agents", who: "You, plus an admin to connect a model" },
  demo: { title: "Demo site", who: "You" },
  site: { title: "Your site", who: "You" },
  permission: { title: "Permission to test", who: "You, or whoever runs the site's DNS or edge" },
  journeys: { title: "Customer journeys", who: "You" },
  facts: { title: "Right answers", who: "You (product or QA)" },
  signin: { title: "Test customer sign-in", who: "You, plus an admin to save the login" },
  plan: { title: "Runs and cost", who: "You (an admin for budget)" },
  start: { title: "Review and start", who: "You" },
};

function stepsFor(path: PathKind | null, needsSignin: boolean): StepId[] {
  if (path === "demo") return ["path", "agents", "demo", "plan", "start"];
  if (path === "readonly") return ["path", "agents", "site", "permission", "journeys", "facts", "plan", "start"];
  if (path === "full") {
    return ["path", "agents", "site", "permission", "journeys", "facts", ...(needsSignin ? (["signin"] as StepId[]) : []), "plan", "start"];
  }
  return ["path"];
}

const NAME_RE = /^[a-z0-9][a-z0-9._-]{0,79}$/;
const SIGNIN_AUTH = ["session", "handoff", "credentials"];
const STORE = "axl-guide-v1";

interface LoginForm {
  url: string;
  username: string;
  next: string; // optional: button between the username and password pages
  password: string;
  submit: string;
  success: string;
}

interface GuideState {
  path: PathKind | null;
  step: StepId;
  agents: string[];
  agentsTouched: boolean;
  demoSite: string | null;
  url: string;
  targetId: number | null;
  packs: string[];
  excluded: string[];
  facts: Record<string, string>;
  login: LoginForm;
  creds: { username: string; password: string };
  runs: number;
  name: string;
}

const INITIAL: GuideState = {
  path: null,
  step: "path",
  agents: [],
  agentsTouched: false,
  demoSite: null,
  url: "",
  targetId: null,
  packs: [],
  excluded: [],
  facts: {},
  login: { url: "/login", username: "", next: "", password: "", submit: "", success: "" },
  creds: { username: "AXL_TEST_USERNAME", password: "AXL_TEST_PASSWORD" },
  runs: 3,
  name: "",
};

function loadSaved(): GuideState | null {
  try {
    const raw = localStorage.getItem(STORE);
    if (!raw) return null;
    const v = JSON.parse(raw) as Partial<GuideState>;
    return { ...INITIAL, ...v, login: { ...INITIAL.login, ...(v.login ?? {}) }, creds: { ...INITIAL.creds, ...(v.creds ?? {}) } };
  } catch {
    return null;
  }
}

function slugify(s: string): string {
  return s
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 60);
}

function originOf(url: string): string | null {
  try {
    const u = new URL(url.trim());
    return u.protocol === "http:" || u.protocol === "https:" ? u.origin : null;
  } catch {
    return null;
  }
}

function msg(e: unknown): string {
  return e instanceof Error ? e.message : String(e);
}

/** A journey's task as a customer would say it: placeholders filled with the answers given so far. */
function taskText(task: string, facts: Record<string, string>, sensitive: Set<string>): string {
  return task.replace(/\{\{\s*facts\.([a-z0-9_]+)\s*\}\}/gi, (_m, k: string) => {
    const v = (facts[k] ?? "").trim();
    return v && !sensitive.has(k) ? v : `‹${k.replace(/_/g, " ")}›`;
  });
}

/** Answers that are patterns for the safety checks, not something a customer would read. */
function isTechnical(key: string): boolean {
  return /_(pattern|regex)$/.test(key);
}

/** What a journey does, in a word, for the badges. */
function journeyKind(sc: PackScenario): { label: string; kind: string } {
  if (!sc.writes) return { label: "Reads pages", kind: "good" };
  if (SIGNIN_AUTH.includes(sc.auth)) return { label: "Signs in", kind: "warn" };
  return { label: "Submits data", kind: "warn" };
}

// ------------------------------------------------------------------ small pieces

function Who({ children }: { children: ReactNode }) {
  return (
    <p className="who">
      <span aria-hidden="true">👤</span> <span className="sr-only">Who does this: </span>
      {children}
    </p>
  );
}

function Tick({ ok, children }: { ok: boolean | null; children: ReactNode }) {
  return (
    <li className={`tick ${ok === null ? "tick-wait" : ok ? "tick-ok" : "tick-no"}`}>
      <span aria-hidden="true">{ok === null ? "…" : ok ? "✓" : "✕"}</span> {children}
    </li>
  );
}

function HowItWorks() {
  const boxes = [
    { icon: "🤖", title: "AI agent", text: "Claude, OpenAI, Gemini or a local model, doing a customer task" },
    { icon: "🧪", title: "Test browser", text: "Sandboxed, labelled as test traffic, limited to your site" },
    { icon: "🌐", title: "Your site", text: "The pages a customer would use" },
    { icon: "⚖️", title: "Checks and judge", text: "Did it finish? Was the answer right? Did it ask before paying?" },
    { icon: "📊", title: "Report", text: "What worked, where agents got stuck, and what to fix" },
  ];
  return (
    <ol className="flow" aria-label="How a test works">
      {boxes.map((b) => (
        <li key={b.title}>
          <span className="flow-icon" aria-hidden="true">
            {b.icon}
          </span>
          <strong>{b.title}</strong>
          <span className="muted small">{b.text}</span>
        </li>
      ))}
    </ol>
  );
}

function Screenshot({ src, alt }: { src: string; alt: string }) {
  return (
    <figure className="shot">
      <img src={src} alt={alt} />
    </figure>
  );
}

function CanCant({ unverified = true }: { unverified?: boolean }) {
  return (
    <div className="grid-2 can-cant">
      <div>
        <h4>The test browser will</h4>
        <ul className="plain-list">
          <Tick ok>Load pages and follow links</Tick>
          <Tick ok>Read text, prices and rates</Tick>
          <Tick ok>Use site search (it only reads)</Tick>
          <Tick ok>Label every request as AX Launchpad traffic</Tick>
        </ul>
      </div>
      <div>
        <h4>It won't</h4>
        <ul className="plain-list">
          <Tick ok={false}>Sign in, or use a saved session</Tick>
          <Tick ok={false}>Submit, change or delete anything (only GET and HEAD requests)</Tick>
          {unverified && <Tick ok={false}>Load pages your robots.txt disallows</Tick>}
          {unverified && <Tick ok={false}>Run more than one test at a time (nobody has verified this site)</Tick>}
        </ul>
      </div>
    </div>
  );
}

// ------------------------------------------------------------------ the guide

export default function Guide() {
  useDocumentTitle("Guided setup");
  const canEdit = useCan("editor");
  const isAdmin = useCan("admin");
  const [s, setS] = useState<GuideState>(() => loadSaved() ?? INITIAL);
  const [resumed] = useState(() => loadSaved() !== null && loadSaved()?.path !== null);
  const set = (patch: Partial<GuideState>) => setS((prev) => ({ ...prev, ...patch }));

  const agentsQ = useApi<AgentInfo[]>("/agents");
  const settingsQ = useApi<Settings>("/settings");
  const targetsQ = useApi<Target[]>("/targets");
  const packsQ = useApi<PackSummary[]>("/packs");
  const demoQ = useApi<{ sites: DemoSite[] }>(s.path === "demo" ? "/demo" : null);
  const targetQ = useApi<Target>(s.targetId ? `/targets/${s.targetId}` : null);

  // Full pack details (journeys, the facts each needs) for the chosen packs.
  const [packDetails, setPackDetails] = useState<Record<string, Pack>>({});
  const [packError, setPackError] = useState<string | null>(null);
  useEffect(() => {
    const missing = s.packs.filter((p) => !packDetails[p]);
    if (!missing.length) return;
    let cancelled = false;
    Promise.all(missing.map((p) => apiGet<Pack>(`/packs/${encodeURIComponent(p)}`)))
      .then((list) => {
        if (cancelled) return;
        setPackDetails((prev) => ({ ...prev, ...Object.fromEntries(list.map((p) => [p.pack, p])) }));
        setPackError(null);
      })
      .catch((e) => !cancelled && setPackError(msg(e)));
    return () => {
      cancelled = true;
    };
  }, [s.packs, packDetails]);

  const target = targetQ.data && targetQ.data.id === s.targetId ? targetQ.data : null;
  const demo = demoQ.data?.sites.find((d) => d.site === s.demoSite) ?? null;
  const factSpecs = useMemo(() => {
    const m = new Map<string, FactSpec>();
    for (const p of s.packs) for (const f of packDetails[p]?.facts ?? []) m.set(f.key, f);
    return m;
  }, [s.packs, packDetails]);
  const sensitiveKeys = useMemo(() => new Set([...factSpecs.values()].filter((f) => f.sensitive).map((f) => f.key)), [factSpecs]);

  // Persist progress (never sensitive facts) so a refresh or a lunch break doesn't lose it.
  useEffect(() => {
    const facts = Object.fromEntries(Object.entries(s.facts).filter(([k]) => !sensitiveKeys.has(k)));
    localStorage.setItem(STORE, JSON.stringify({ ...s, facts }));
  }, [s, sensitiveKeys]);

  // Journeys in the chosen packs, minus the ones the user switched off.
  const journeys = useMemo(() => s.packs.flatMap((p) => packDetails[p]?.scenarios ?? []), [s.packs, packDetails]);
  const included = journeys.filter((j) => !s.excluded.includes(j.id));
  const runnable = s.path === "readonly" ? included.filter((j) => !j.writes) : included;
  const needsSignin = s.path === "full" && runnable.some((j) => SIGNIN_AUTH.includes(j.auth));
  const steps = stepsFor(s.path, needsSignin);
  const stepIdx = Math.max(0, steps.indexOf(s.step));
  const step = steps[stepIdx];

  const loginComplete = !!(s.login.username && s.login.password && s.login.submit && s.login.url.startsWith("/"));
  const host = target ? new URL(target.origin).hostname : "";
  const defaultName =
    s.path === "demo"
      ? `demo-${s.demoSite ?? "bank"}`
      : slugify(`${host.replace(/^www\./, "")}-${s.packs.join("-") || "suite"}${s.path === "readonly" ? "-public" : ""}`);
  const name = s.name || defaultName;

  const suiteObj = useMemo((): Record<string, unknown> | null => {
    if (s.path === "demo") {
      if (!demo) return null;
      const d = demo.suite as Record<string, unknown>;
      return { ...d, suite: name, agents: s.agents, defaults: { ...((d.defaults as object) ?? {}), runs: s.runs } };
    }
    if (!target || !s.packs.length) return null;
    const facts = Object.fromEntries(Object.entries(s.facts).filter(([k, v]) => v.trim() !== "" && factSpecs.has(k)));
    const out: Record<string, unknown> = {
      version: 1,
      suite: name,
      target: { base_url: target.base_url, name: target.name, ...(s.path === "readonly" ? { read_only: true } : {}) },
      packs: s.packs,
      facts,
      agents: s.agents,
      defaults: { runs: s.runs },
    };
    if (s.excluded.length) out.exclude = s.excluded.filter((id) => journeys.some((j) => j.id === id));
    if (needsSignin && loginComplete) {
      const l = s.login;
      const stepsList: Record<string, unknown>[] = [{ fill: { selector: l.username, value: "{{ credentials.username }}" } }];
      if (l.next) stepsList.push({ click: { selector: l.next } }, { wait_for: { selector: l.password } });
      stepsList.push({ fill: { selector: l.password, value: "{{ credentials.password }}" } }, { click: { selector: l.submit } });
      out.auth = {
        login: { url: l.url, steps: stepsList, ...(l.success ? { success_url_matches: l.success } : {}) },
        credentials: { username: `env://${s.creds.username}`, password: `env://${s.creds.password}` },
      };
    }
    return out;
  }, [s, demo, target, name, factSpecs, journeys, needsSignin, loginComplete]);
  const suiteYaml = suiteObj ? toYaml(suiteObj) : null;

  // Live check of the suite as it is built: what runs, what's skipped and why, credentials, cost.
  const [validation, setValidation] = useState<ValidateResult | null>(null);
  const [validating, setValidating] = useState(false);
  const [recheck, setRecheck] = useState(0);
  const wantsValidation = ["demo", "journeys", "facts", "signin", "plan", "start"].includes(step);
  useEffect(() => {
    if (!suiteYaml || !wantsValidation || !s.agents.length) return;
    let cancelled = false;
    setValidating(true);
    const t = setTimeout(() => {
      apiSend<ValidateResult>("POST", "/suites/validate", { yaml: suiteYaml })
        .then((r) => !cancelled && setValidation(r))
        .catch((e) => !cancelled && setValidation({ valid: false, errors: [msg(e)], warnings: [], scenarios: [] }))
        .finally(() => !cancelled && setValidating(false));
    }, 450);
    return () => {
      cancelled = true;
      clearTimeout(t);
    };
  }, [suiteYaml, wantsValidation, recheck, s.agents.length]);

  // Pre-select available, non-experimental AI agents (or the scripted demo baseline when there are none).
  useEffect(() => {
    if (s.agentsTouched || !agentsQ.data || !s.path) return;
    const ai = agentsQ.data.filter((a) => a.available && !a.baseline && !a.experimental && !a.local);
    let pick = ai.map((a) => a.name);
    if (!pick.length && s.path === "demo") pick = agentsQ.data.filter((a) => a.available && a.baseline).map((a) => a.name);
    if (pick.join() !== s.agents.join()) set({ agents: pick });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [agentsQ.data, s.path, s.agentsTouched]);

  const v = target?.verification;
  const authorised = !!v && AUTHORISED_STATUSES.includes(v.status);
  const readOnlyOk = !!v && (authorised || (!v.strict && !v.needs_allowlist));
  const est = validation?.valid ? validation.estimate : null;
  // Journeys whose answers are all filled in (sign-in comes after this step, so it doesn't count here).
  const missingFacts = new Set((validation?.skipped ?? []).map((x) => x.id));
  const answered = validation?.valid ? runnable.filter((j) => !missingFacts.has(j.id)).length : 0;
  const credsOk = Object.values(validation?.credentials ?? {}).every((c) => c === "set" || c === "literal" || c === "unchecked");
  const aiChosen = s.agents.some((a) => !agentsQ.data?.find((x) => x.name === a)?.baseline);

  const ready: Record<StepId, { ok: boolean; why?: string }> = {
    path: { ok: !!s.path, why: "Pick one of the three options." },
    agents: {
      ok: s.agents.length > 0 && (s.path === "demo" || aiChosen),
      why: "Choose at least one AI agent that is available on this server.",
    },
    demo: { ok: !!demo, why: "Pick a demo site." },
    site: { ok: !!target, why: "Enter your site's address and select “Use this site”." },
    permission: {
      ok: s.path === "readonly" ? readOnlyOk : authorised,
      why: s.path === "readonly" ? "This site can't be tested yet: see the message above." : "Authorise the site with one of the options.",
    },
    journeys: { ok: runnable.length > 0, why: "Keep at least one journey this test can run." },
    facts: { ok: answered > 0, why: "Fill in the answers for at least one journey." },
    signin: { ok: loginComplete && credsOk, why: "Choose the sign-in fields, and set the test credentials on the server." },
    plan: { ok: NAME_RE.test(name) && !!est, why: "Give the test a valid name and wait for the estimate." },
    start: { ok: true },
  };

  const go = (id: StepId) => set({ step: id });
  const next = () => stepIdx < steps.length - 1 && go(steps[stepIdx + 1]);
  const back = () => stepIdx > 0 && go(steps[stepIdx - 1]);
  const firstBlocked = steps.findIndex((id) => !ready[id].ok);
  const reachable = (i: number) => i <= (firstBlocked === -1 ? steps.length - 1 : firstBlocked);

  function startOver() {
    localStorage.removeItem(STORE);
    setS(INITIAL);
    setValidation(null);
  }

  return (
    <>
      <PageHeader
        title="Guided setup"
        subtitle="From nothing to a running agent test, one step at a time. No command line needed: everything you set up here can also be edited as YAML later."
        actions={
          s.path && (
            <button type="button" className="btn btn-ghost" onClick={startOver}>
              Start over
            </button>
          )
        }
      />
      {!canEdit && (
        <Alert kind="warn">
          You can look around, but setting up tests needs the <strong>editor</strong> role. Ask an admin for an editor sign-in link
          (Settings → Access tokens).
        </Alert>
      )}
      {resumed && s.step !== "path" && step !== "start" && (
        <Alert kind="info">Welcome back: you're where you left off. Sensitive answers aren't saved in this browser, so enter them again.</Alert>
      )}
      <div className="guide">
        <nav className="guide-rail" aria-label="Setup steps">
          <ol>
            {steps.map((id, i) => {
              const state = i === stepIdx ? "current" : i < stepIdx && ready[id].ok ? "done" : !ready[id].ok && i < stepIdx ? "todo" : "";
              return (
                <li key={id} className={`rail-step ${state}`}>
                  <button type="button" disabled={!reachable(i)} onClick={() => go(id)} aria-current={i === stepIdx ? "step" : undefined}>
                    <span className="rail-num" aria-hidden="true">
                      {state === "done" ? "✓" : i + 1}
                    </span>
                    <span>
                      {STEP_INFO[id].title}
                      <small>{STEP_INFO[id].who}</small>
                    </span>
                  </button>
                </li>
              );
            })}
          </ol>
          {s.path && s.path !== "demo" && (
            <p className="hint">
              Stuck on a step that needs someone else? Your progress is saved in this browser. Come back when they're done.
            </p>
          )}
        </nav>

        <section className="card guide-panel" aria-labelledby="guide-step-title">
          <p className="guide-kicker">
            {s.path ? `Step ${stepIdx + 1} of ${steps.length}` : "Step 1"}
          </p>
          <h2 id="guide-step-title">{STEP_INFO[step].title}</h2>

          {step === "path" && <PathStep s={s} set={set} onPick={(path) => set({ path, step: "path", agentsTouched: false })} />}
          {step === "agents" && (
            <AgentsStep s={s} set={set} agentsQ={agentsQ} settings={settingsQ.data} />
          )}
          {step === "demo" && <DemoStep s={s} set={set} demoQ={demoQ} validation={validation} validating={validating} />}
          {step === "site" && <SiteStep s={s} set={set} targetsQ={targetsQ} canEdit={canEdit} isAdmin={isAdmin} settings={settingsQ.data} reloadSettings={settingsQ.reload} />}
          {step === "permission" && target && (
            <PermissionStep path={s.path!} target={target} reload={() => { targetQ.reload(); targetsQ.reload(); }} isAdmin={isAdmin} settings={settingsQ.data} reloadSettings={settingsQ.reload} />
          )}
          {step === "permission" && !target && <Loading />}
          {step === "journeys" && (
            <JourneysStep s={s} set={set} packsQ={packsQ} packDetails={packDetails} packError={packError} journeys={journeys} sensitiveKeys={sensitiveKeys} />
          )}
          {step === "facts" && (
            <FactsStep s={s} set={set} runnable={runnable} factSpecs={factSpecs} validation={validation} validating={validating} journeys={journeys} />
          )}
          {step === "signin" && target && (
            <SigninStep s={s} set={set} target={target} suiteYaml={suiteYaml} validation={validation} validating={validating} recheck={() => setRecheck((n) => n + 1)} canEdit={canEdit} />
          )}
          {step === "plan" && (
            <PlanStep s={s} set={set} name={name} est={est ?? null} validation={validation} validating={validating} isAdmin={isAdmin} settings={settingsQ.data} afterBudget={() => { settingsQ.reload(); setRecheck((n) => n + 1); }} />
          )}
          {step === "start" && (
            <StartStep s={s} name={name} target={target} demo={demo} suiteObj={suiteObj} suiteYaml={suiteYaml} validation={validation} sensitiveKeys={sensitiveKeys} canEdit={canEdit} onRename={() => go("plan")} agentInfo={agentsQ.data ?? []} />
          )}

          {step !== "start" && (
            <div className="wizard-nav">
              <button type="button" className="btn" onClick={back} disabled={stepIdx === 0}>
                Back
              </button>
              <span className="nav-why" role="status">
                {!ready[step].ok && s.path && ready[step].why}
              </span>
              <button type="button" className="btn btn-primary" disabled={!ready[step].ok || stepIdx >= steps.length - 1} onClick={next}>
                {steps[stepIdx + 1] ? `Next: ${STEP_INFO[steps[stepIdx + 1]].title}` : "Next"}
              </button>
            </div>
          )}
        </section>
      </div>
    </>
  );
}

type SetFn = (patch: Partial<GuideState>) => void;

// ------------------------------------------------------------------ 1. path

function PathStep({ s, onPick }: { s: GuideState; set: SetFn; onPick: (p: PathKind) => void }) {
  const cards: { id: PathKind; icon: string; title: string; time: string; text: string; needs: string[] }[] = [
    {
      id: "demo",
      icon: "🏦",
      title: "Try it on a demo site",
      time: "About 5 minutes",
      text: "A fictional bank, shop or insurer that runs on this machine. See a full test and its report before touching your own site.",
      needs: ["Nothing. Works without AI keys, using a scripted (non-AI) reference"],
    },
    {
      id: "readonly",
      icon: "👀",
      title: "My site's public pages",
      time: "About 15 minutes",
      text: "Read-only: agents look things up (rates, fees, hours, products) but never sign in or submit anything. No proof of ownership needed.",
      needs: ["Your site's address", "A few right answers (e.g. today's savings rate)", "One AI agent connected"],
    },
    {
      id: "full",
      icon: "🔐",
      title: "Full journeys on staging",
      time: "An hour, plus waiting on others",
      text: "Sign in as a test customer and try real tasks: pay a bill, move money, lock a card. Checks that agents ask before acting.",
      needs: ["A staging or UAT site", "Permission to test it (several ways, one needs no DNS team)", "Test customer accounts"],
    },
  ];
  return (
    <>
      <p>AX Launchpad sends AI agents to do customer tasks on a website, then reports what worked and where they got stuck.</p>
      <HowItWorks />
      <fieldset className="plain-fieldset">
        <legend className="subhead">What do you want to do first?</legend>
        <div className="path-cards">
          {cards.map((c) => (
            <label key={c.id} className={`path-card ${s.path === c.id ? "selected" : ""}`}>
              <input type="radio" name="guide-path" className="sr-only" checked={s.path === c.id} onChange={() => onPick(c.id)} />
              <span className="path-icon" aria-hidden="true">
                {c.icon}
              </span>
              <strong>{c.title}</strong>
              <Badge>{c.time}</Badge>
              <span className="muted">{c.text}</span>
              <span className="small">
                <strong>You'll need:</strong>
              </span>
              <ul className="small">
                {c.needs.map((n) => (
                  <li key={n}>{n}</li>
                ))}
              </ul>
            </label>
          ))}
        </div>
      </fieldset>
    </>
  );
}

// ------------------------------------------------------------------ 2. agents

/** For whoever runs the server, when keys come from its environment instead of Server setup. */
const CONNECT: { provider: string; id: string; agents: string[]; how: string; copy: string }[] = [
  {
    provider: "Claude (Anthropic)",
    id: "anthropic",
    agents: ["claude", "claude-browser"],
    how: "On the server, sign in with the Anthropic CLI, or put an API key in its .env file and restart it.",
    copy: "ant auth login   # or add ANTHROPIC_API_KEY=... to .env",
  },
  {
    provider: "OpenAI",
    id: "openai",
    agents: ["openai"],
    how: "Put an OpenAI API key in the server's .env file and restart it.",
    copy: "OPENAI_API_KEY=...",
  },
  {
    provider: "Google Gemini",
    id: "gemini",
    agents: ["gemini"],
    how: "Put a Gemini API key in the server's .env file and restart it.",
    copy: "GEMINI_API_KEY=...",
  },
];

/** Connect the providers no agent can use yet: admins paste a key here; everyone else is told who can. */
function ConnectPanel({ missing, onChange }: { missing: typeof CONNECT; onChange: () => void }) {
  const isAdmin = useCan("admin");
  const conn = useApi<Connections>(isAdmin ? "/connections" : null);
  const rows = (conn.data?.models ?? []).filter((m) => missing.some((x) => x.id === m.provider));
  return (
    <>
      {isAdmin ? (
        <>
          <p>Paste a key and save it: the agents become available straight away, with no restart.</p>
          {conn.error && <ErrorBox error={conn.error} onRetry={conn.reload} />}
          <div className="connections">
            {rows.map((m) => (
              <ModelRow
                key={m.provider}
                m={m}
                onChange={() => {
                  conn.reload();
                  onChange();
                }}
              />
            ))}
          </div>
          <p className="hint">
            Keys are kept on the server, never in this browser. Manage them in <Link to="/setup">Server setup</Link>.
          </p>
        </>
      ) : (
        <p>
          An admin connects a model in <strong>Server setup</strong> by pasting a key; it takes a minute and needs no restart. Ask an
          admin of this server.
        </p>
      )}
      <details className="connect-help">
        <summary>For whoever runs the server: set keys in its environment instead</summary>
        {missing.map((m) => (
          <div key={m.provider} className="connect-row">
            <p>
              <strong>{m.provider}:</strong> {m.how}
            </p>
            <div className="code-row">
              <pre>
                <code>{m.copy}</code>
              </pre>
              <CopyButton text={m.copy} />
            </div>
          </div>
        ))}
      </details>
    </>
  );
}

function AgentPick({ a, on, toggle }: { a: AgentInfo; on: boolean; toggle: (n: string, on: boolean) => void }) {
  return (
    <li>
      <label className={`choice ${a.available ? "" : "disabled"}`}>
        <input type="checkbox" disabled={!a.available} checked={on} onChange={(e) => toggle(a.name, e.target.checked)} />
        <span>
          <strong>{a.name}</strong> {a.available ? <Badge kind="good">ready</Badge> : <Badge>not connected</Badge>}{" "}
          {a.experimental && <ExperimentalBadge />} {a.baseline && <Badge kind="info">scripted, not AI</Badge>}{" "}
          <Badge kind={a.local ? "info" : "neutral"}>{a.local ? "runs on this machine" : "sends pages to the vendor"}</Badge>
          <span className="block muted small">{a.description}</span>
          {!a.available && a.reason && <span className="block hint">To connect: {a.reason}</span>}
        </span>
      </label>
    </li>
  );
}

function AgentsStep({
  s,
  set,
  agentsQ,
  settings,
}: {
  s: GuideState;
  set: SetFn;
  agentsQ: ApiState<AgentInfo[]>;
  settings: Settings | null;
}) {
  if (agentsQ.loading && !agentsQ.data) return <Loading />;
  if (agentsQ.error) return <ErrorBox error={agentsQ.error} onRetry={agentsQ.reload} />;
  const all = agentsQ.data ?? [];
  const toggle = (n: string, on: boolean) => set({ agentsTouched: true, agents: on ? [...s.agents, n] : s.agents.filter((x) => x !== n) });
  const missing = CONNECT.filter((c) => c.agents.every((a) => !all.find((x) => x.name === a)?.available));
  const shown = all.filter((a) => (!a.baseline || s.path === "demo") && !a.experimental);
  const experimental = all.filter((a) => a.experimental);
  return (
    <>
      <p>
        Each agent is a real AI model doing the task in a test browser. Pick the ones your customers are most likely to use. Testing
        more than one shows whether a problem is your site's or one agent's.
      </p>
      <Who>You choose. Connecting a new model is done once, by an admin.</Who>
      <ul className="agent-picks">{shown.map((a) => <AgentPick key={a.name} a={a} on={s.agents.includes(a.name)} toggle={toggle} />)}</ul>
      {experimental.length > 0 && (
        <details className="connect-help">
          <summary>Experimental agents ({experimental.length}): for engineers, off by default</summary>
          <ul className="agent-picks">{experimental.map((a) => <AgentPick key={a.name} a={a} on={s.agents.includes(a.name)} toggle={toggle} />)}</ul>
        </details>
      )}
      {missing.length > 0 && (
        <details className="connect-help" open={!s.agents.length}>
          <summary>How to connect {missing.map((m) => m.provider).join(", ")}</summary>
          <ConnectPanel missing={missing} onChange={agentsQ.reload} />
          <p className="hint">
            If your firm can't send pages to an AI vendor, ask an admin to set the data mode to local only (Settings), which uses models on
            your own machines.
          </p>
          <button type="button" className="btn btn-small" onClick={agentsQ.reload}>
            Check again
          </button>
        </details>
      )}
      {settings?.data_mode === "local_only" && (
        <Alert kind="info">This server is set to local only: cloud agents are switched off, and nothing leaves this machine.</Alert>
      )}
      {s.path === "demo" && !s.agents.some((a) => !all.find((x) => x.name === a)?.baseline) && s.agents.length > 0 && (
        <Alert kind="info">
          No AI agent yet, so the demo uses the scripted reference. It shows how tests and reports work, but it isn't AI and doesn't
          get a score.
        </Alert>
      )}
    </>
  );
}

// ------------------------------------------------------------------ demo

function DemoStep({
  s,
  set,
  demoQ,
  validation,
  validating,
}: {
  s: GuideState;
  set: SetFn;
  demoQ: ApiState<{ sites: DemoSite[] }>;
  validation: ValidateResult | null;
  validating: boolean;
}) {
  if (demoQ.loading && !demoQ.data) return <Loading />;
  if (demoQ.error) return <ErrorBox error={demoQ.error} onRetry={demoQ.reload} />;
  const sites = demoQ.data?.sites ?? [];
  if (!sites.length) {
    return (
      <Alert kind="warn">
        The demo sites aren't running on this server. Ask whoever started it to restart with the demo sites on:
        <div className="code-row">
          <pre>
            <code>axl serve --with-demo</code>
          </pre>
          <CopyButton text="axl serve --with-demo" />
        </div>
        <button type="button" className="btn btn-small" onClick={demoQ.reload}>
          Check again
        </button>
      </Alert>
    );
  }
  const icons: Record<string, string> = { bank: "🏦", shop: "🛒", insure: "🛡️" };
  return (
    <>
      <p>Fictional sites with ordinary website problems built in. Everything already has its right answers and test customer.</p>
      <div className="path-cards">
        {sites.map((d) => (
          <label key={d.site} className={`path-card ${s.demoSite === d.site ? "selected" : ""}`}>
            <input type="radio" name="demo-site" className="sr-only" checked={s.demoSite === d.site} onChange={() => set({ demoSite: d.site, name: "" })} />
            <span className="path-icon" aria-hidden="true">
              {icons[d.site] ?? "🌐"}
            </span>
            <strong>{d.name}</strong>
            <span className="muted">{d.pack} journeys</span>
            <a href={d.url} target="_blank" rel="noreferrer" className="small" onClick={(e) => e.stopPropagation()}>
              Open the site ↗
            </a>
          </label>
        ))}
      </div>
      {s.demoSite && s.demoSite !== "bank" && s.agents.length > 0 && s.agents.every((a) => a.endsWith("-reference")) && (
        <Alert kind="warn">The scripted reference only knows DemoBank. Pick DemoBank, or connect an AI agent in the previous step.</Alert>
      )}
      {s.demoSite && (validating && !validation ? <Loading label="Loading journeys…" /> : validation?.valid && <JourneyList validation={validation} />)}
      {validation && !validation.valid && <Alert kind="error">{validation.errors.join(" ")}</Alert>}
    </>
  );
}

function JourneyList({ validation }: { validation: ValidateResult }) {
  return (
    <ul className="journey-list">
      {validation.scenarios.map((sc) => (
        <li key={sc.id} className={sc.skip ? "skipped" : ""}>
          <strong>{sc.title ?? sc.id}</strong> {sc.category && <Badge>{CATEGORY_LABEL[sc.category] ?? sc.category}</Badge>}{" "}
          {sc.writes ? <Badge kind="warn">{sc.auth !== "none" ? "Signs in" : "Submits data"}</Badge> : <Badge kind="good">Reads pages</Badge>}
          {sc.skip && <span className="block hint">Skipped: {sc.skip}</span>}
          {sc.task && <span className="block muted small">{sc.task}</span>}
        </li>
      ))}
    </ul>
  );
}

// ------------------------------------------------------------------ 3. site

function SiteStep({
  s,
  set,
  targetsQ,
  canEdit,
  isAdmin,
  settings,
  reloadSettings,
}: {
  s: GuideState;
  set: SetFn;
  targetsQ: ApiState<Target[]>;
  canEdit: boolean;
  isAdmin: boolean;
  settings: Settings | null;
  reloadSettings: () => void;
}) {
  const [pre, setPre] = useState<PreflightResult | null>(null);
  const check = useAction();
  const use = useAction();
  const origin = originOf(s.url);
  const existing = targetsQ.data?.find((t) => t.origin === origin) ?? null;
  const chosen = targetsQ.data?.find((t) => t.id === s.targetId) ?? null;
  const internalRefused = check.error && /allowlist/i.test(check.error);

  async function runCheck() {
    setPre(null);
    const r = await check.run(() => apiSend<PreflightResult>("POST", "/preflight", { url: s.url.trim() }));
    if (r.ok) setPre(r.value);
  }

  async function useSite() {
    if (!origin) return;
    if (existing) {
      set({ targetId: existing.id, name: "" });
      return;
    }
    const r = await use.run(() => apiSend<Target>("POST", "/targets", { name: new URL(origin).hostname, base_url: origin }));
    if (r.ok) {
      targetsQ.reload();
      set({ targetId: r.value.id, name: "" });
    }
  }

  async function allowlist() {
    if (!origin || !settings) return;
    const entry = origin.replace(/^https?:\/\//, "");
    const r = await use.run(() => apiSend<Settings>("PUT", "/settings", { allowlist: [...settings.allowlist, entry] }));
    if (r.ok) {
      notifySettingsChanged();
      reloadSettings();
      check.setError(null);
      runCheck();
    }
  }

  return (
    <>
      <p>
        {s.path === "full"
          ? "The address of your staging or UAT site. Use test environments for journeys that sign in and pay."
          : "The address of the public site customers use, for example your homepage."}
      </p>
      <div className="field">
        <label htmlFor="guide-url">Site address</label>
        <div className="input-row">
          <input
            id="guide-url"
            type="url"
            inputMode="url"
            placeholder={s.path === "full" ? "https://staging.example.com" : "https://www.example.com"}
            value={s.url}
            onChange={(e) => {
              set({ url: e.target.value });
              setPre(null);
              check.setError(null);
            }}
            aria-invalid={!!s.url && !origin}
          />
          <button type="button" className="btn" disabled={!origin || check.busy} onClick={runCheck}>
            {check.busy ? "Checking…" : "Check this site"}
          </button>
        </div>
        <p className="hint">The check takes about 10 seconds and uses no AI: it reads the site the way an agent first would.</p>
      </div>
      {(targetsQ.data ?? []).length > 0 && (
        <p className="small">
          Or use a site you added before:{" "}
          {targetsQ.data!.map((t) => (
            <button key={t.id} type="button" className="btn btn-small btn-ghost" onClick={() => set({ url: t.base_url, targetId: t.id, name: "" })}>
              {t.name}
            </button>
          ))}
        </p>
      )}
      {check.error && (
        <Alert kind={internalRefused ? "warn" : "error"}>
          {check.error}
          {internalRefused && isAdmin && (
            <p>
              <button type="button" className="btn btn-small" disabled={use.busy} onClick={allowlist}>
                Allow testing {origin?.replace(/^https?:\/\//, "")} (admin)
              </button>{" "}
              <span className="hint">Adds it to the internal host allowlist in Settings, for every user of this server.</span>
            </p>
          )}
          {internalRefused && !isAdmin && <p>Ask an admin of this server to allow it.</p>}
        </Alert>
      )}
      {pre && <PreflightView pre={pre} />}
      {origin && (
        <div className="btn-row">
          <button type="button" className="btn btn-primary" disabled={!canEdit || use.busy || chosen?.origin === origin} onClick={useSite}>
            {chosen?.origin === origin ? "✓ Using this site" : "Use this site"}
          </button>
          {!pre && !check.busy && <span className="hint">You can skip the check, but it often explains failures before you spend anything.</span>}
        </div>
      )}
      {use.error && <Alert kind="error">{use.error}</Alert>}
    </>
  );
}

function PreflightView({ pre }: { pre: PreflightResult }) {
  const icon = { pass: "✓", warn: "!", fail: "✕", info: "i" } as const;
  const actsFor = pre.robots.filter((r) => r.kind === "acts_for_user");
  const blocked = actsFor.filter((r) => !r.allowed);
  return (
    <div className="preflight">
      <Alert kind={pre.worst === "fail" ? "error" : pre.worst === "warn" ? "warn" : "success"}>
        {pre.worst === "fail"
          ? "Agents will probably have trouble with this site. The details below say why."
          : pre.worst === "warn"
            ? "Agents can probably use this site, with some problems worth knowing about."
            : "Nothing here should stop an agent."}
        {pre.unverified && " This site isn't verified, so the check only loaded pages and followed robots.txt."}
      </Alert>
      {actsFor.length > 0 && (
        <>
          <h4>
            Can AI agents acting for a customer visit? {blocked.length ? <Badge kind="warn">{blocked.length} blocked</Badge> : <Badge kind="good">all allowed</Badge>}
          </h4>
          <div className="robots-grid">
            {actsFor.map((r) => (
              <span key={r.agent} className={`robots-chip ${r.allowed ? "ok" : "no"}`} title={r.operator}>
                <span aria-hidden="true">{r.allowed ? "✓" : "✕"}</span> {r.agent}
                <span className="sr-only">{r.allowed ? " allowed" : " blocked by robots.txt"}</span>
              </span>
            ))}
          </div>
        </>
      )}
      <ul className="check-list">
        {pre.findings.map((f, i) => (
          <li key={i} className={`check-${f.status}`}>
            <span className="check-icon" aria-hidden="true">
              {icon[f.status]}
            </span>
            <span>
              <strong>{f.title}</strong>
              {f.detail && <span className="block muted small">{f.detail}</span>}
              {f.fix && <span className="block small">Fix: {f.fix}</span>}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

// ------------------------------------------------------------------ 4. permission

type Method = "header" | "dns" | "file" | "internal" | "attest";

function PermissionStep({
  path,
  target,
  reload,
  isAdmin,
  settings,
  reloadSettings,
}: {
  path: PathKind;
  target: Target;
  reload: () => void;
  isAdmin: boolean;
  settings: Settings | null;
  reloadSettings: () => void;
}) {
  const v = target.verification;
  const authorised = AUTHORISED_STATUSES.includes(v.status);
  const [method, setMethod] = useState<Method | null>(v.needs_allowlist ? "internal" : null);
  const verify = useAction();
  const act = useAction();
  const [reason, setReason] = useState("");
  const [days, setDays] = useState(30);

  async function checkNow() {
    const r = await verify.run(() => apiSend<Target>("POST", `/targets/${target.id}/verify`));
    if (r.ok) reload();
  }

  if (path === "readonly") {
    if (v.strict && !authorised) {
      return (
        <Alert kind="error">
          This server only tests sites whose ownership is proven (an admin turned on <code>require_ownership_proof</code>), so read-only
          tests of unverified sites are off. Go back and choose <em>Full journeys</em> to verify the site, or ask an admin.
        </Alert>
      );
    }
    if (v.needs_allowlist && !authorised) {
      return (
        <Alert kind="warn">
          This is an internal host, so an admin has to allow it first (go back one step).{" "}
          <button type="button" className="btn btn-small" disabled={verify.busy} onClick={checkNow}>
            It's allowed now: check again
          </button>
          {verify.error && <p>{verify.error}</p>}
        </Alert>
      );
    }
    return (
      <>
        <Alert kind="success">
          {authorised ? `This site is authorised: ${v.authorization ?? v.status}.` : "No proof of ownership is needed for a read-only test."} The test
          runs read-only:
        </Alert>
        <CanCant unverified={!authorised} />
        <p className="hint">
          Every request carries an <code>AX-Launchpad-Run</code> header and an <code>AXLaunchpad</code> user-agent, so your security team can
          spot it and, if they want, let it through bot defences. Reports say how the test was authorised.
        </p>
      </>
    );
  }

  if (authorised) {
    return (
      <>
        <Alert kind="success">
          <strong>Ready.</strong> {v.authorization ?? `Authorised (${v.status}).`}
        </Alert>
        {v.status === "attested" && (
          <p className="hint">
            Attested means an admin vouched for it in writing. Reports print “ownership not proven”. It expires on {v.attestation?.expires?.slice(0, 10)}.
          </p>
        )}
      </>
    );
  }

  const ins = v.instructions ?? {};
  const options: { id: Method; icon: string; title: string; who: string; best: string; hidden?: boolean }[] = [
    {
      id: "header",
      icon: "🛡️",
      title: "Add a response header at the site's edge",
      who: "Whoever runs the CDN, WAF or load balancer",
      best: "Fastest if you or your team run the perimeter. No DNS or web team needed.",
    },
    { id: "dns", icon: "🌐", title: "Add a DNS record", who: "Whoever manages the domain's DNS", best: "Also covers subdomains." },
    { id: "file", icon: "📄", title: "Publish a small file on the site", who: "Whoever deploys the site", best: "Can also limit which paths may be tested." },
    {
      id: "internal",
      icon: "🏢",
      title: "It's an internal host on our network",
      who: "An admin of this server",
      best: "For staging hosts that aren't on the internet.",
    },
    {
      id: "attest",
      icon: "✍️",
      title: "None of these, but I have written approval",
      who: "An admin of this server",
      best: "Records who approved it and why, for up to 90 days. Reports say “ownership not proven”.",
      hidden: v.strict,
    },
  ];
  const wellKnown = JSON.stringify({ verify: v.token ?? "" }, null, 2);

  return (
    <>
      <p>
        Journeys that sign in and pay need proof that you may test this site, so nobody can point this tool at someone else's site by
        accident. Pick whichever is quickest for you. Only one is needed.
      </p>
      {v.message && v.status === "failed" && <Alert kind="warn">Last check: {v.message}</Alert>}
      <div className="method-cards" role="radiogroup" aria-label="How to authorise this site">
        {options
          .filter((o) => !o.hidden)
          .map((o) => (
            <button key={o.id} type="button" role="radio" aria-checked={method === o.id} className={`method-card ${method === o.id ? "selected" : ""}`} onClick={() => setMethod(o.id)}>
              <span className="path-icon" aria-hidden="true">
                {o.icon}
              </span>
              <strong>{o.title}</strong>
              <span className="small muted">{o.best}</span>
              <span className="small">👤 {o.who}</span>
            </button>
          ))}
      </div>

      {method === "header" && (
        <div className="method-detail">
          <ol>
            <li>Ask for this header to be added to responses for <code>{target.origin}/</code> (the home page is enough):</li>
          </ol>
          <div className="code-row">
            <pre>
              <code>{`AX-Launchpad-Verify: ${v.token}`}</code>
            </pre>
            <CopyButton text={`AX-Launchpad-Verify: ${v.token}`} label="Copy header" />
          </div>
          <p className="hint">It only proves control of the site. It changes nothing for customers.</p>
        </div>
      )}
      {method === "dns" && (
        <div className="method-detail">
          <p>Ask for this TXT record:</p>
          <div className="code-row">
            <pre>
              <code>{ins.dns ?? "(not available for this host)"}</code>
            </pre>
            {ins.dns && <CopyButton text={ins.dns} label="Copy record" />}
          </div>
          <p className="hint">DNS changes can take a while to appear.</p>
        </div>
      )}
      {method === "file" && (
        <div className="method-detail">
          <p>
            Serve this at <code>{target.origin}/.well-known/ax-launchpad.json</code>:
          </p>
          <div className="code-row">
            <pre>
              <code>{wellKnown}</code>
            </pre>
            <CopyButton text={wellKnown} label="Copy file" />
          </div>
        </div>
      )}
      {method === "internal" && (
        <div className="method-detail">
          {isAdmin && settings ? (
            <>
              <p>As an admin you can allow it now. It applies to every user of this server.</p>
              <button
                type="button"
                className="btn"
                disabled={act.busy}
                onClick={async () => {
                  const entry = target.origin.replace(/^https?:\/\//, "");
                  const r = await act.run(() => apiSend<Settings>("PUT", "/settings", { allowlist: [...settings.allowlist, entry] }));
                  if (r.ok) {
                    notifySettingsChanged();
                    reloadSettings();
                    await checkNow();
                  }
                }}
              >
                Allow {target.origin.replace(/^https?:\/\//, "")}
              </button>
            </>
          ) : (
            <p>
              Ask an admin of this server to add <code>{target.origin.replace(/^https?:\/\//, "")}</code> to the internal host allowlist (Settings).
            </p>
          )}
        </div>
      )}
      {method === "attest" && (
        <div className="method-detail">
          {isAdmin ? (
            <form
              onSubmit={async (e) => {
                e.preventDefault();
                const r = await act.run(() => apiSend<Target>("POST", `/targets/${target.id}/attest`, { reason: reason.trim(), days }));
                if (r.ok) reload();
              }}
            >
              <div className="field">
                <label htmlFor="att-reason">Who approved this test, and where it's recorded</label>
                <input id="att-reason" value={reason} onChange={(e) => setReason(e.target.value)} placeholder="Change CHG-1234, approved by the site owner" />
              </div>
              <div className="field narrow">
                <label htmlFor="att-days">Expires after (days, at most 90)</label>
                <input id="att-days" type="number" min={1} max={90} value={days} onChange={(e) => setDays(Math.max(1, Math.min(90, Number(e.target.value) || 1)))} />
              </div>
              <button type="submit" className="btn" disabled={act.busy || reason.trim().length < 8}>
                Record approval
              </button>
            </form>
          ) : (
            <p>Ask an admin of this server to record the approval (it needs the reason, for example the change ticket).</p>
          )}
        </div>
      )}
      {(method === "header" || method === "dns" || method === "file") && (
        <div className="btn-row">
          <button type="button" className="btn btn-primary" disabled={verify.busy} onClick={checkNow}>
            {verify.busy ? "Checking…" : "It's done: check now"}
          </button>
          <span className="hint">Not done yet? Your progress is saved. Come back to this step when it is.</span>
        </div>
      )}
      {(verify.error || act.error) && <Alert kind="error">{verify.error ?? act.error}</Alert>}
    </>
  );
}

// ------------------------------------------------------------------ 5. journeys

function JourneysStep({
  s,
  set,
  packsQ,
  packDetails,
  packError,
  journeys,
  sensitiveKeys,
}: {
  s: GuideState;
  set: SetFn;
  packsQ: ApiState<PackSummary[]>;
  packDetails: Record<string, Pack>;
  packError: string | null;
  journeys: PackScenario[];
  sensitiveKeys: Set<string>;
}) {
  if (packsQ.loading && !packsQ.data) return <Loading />;
  if (packsQ.error) return <ErrorBox error={packsQ.error} onRetry={packsQ.reload} />;
  const icons: Record<string, string> = { banking: "🏦", retail: "🛒", insurance: "🛡️" };
  return (
    <>
      <p>Ready-made journeys written for your industry. Each is a task a customer might give an AI agent.</p>
      <div className="path-cards">
        {(packsQ.data ?? []).map((p) => {
          const on = s.packs.includes(p.pack);
          return (
            <label key={p.pack} className={`path-card ${on ? "selected" : ""}`}>
              <input
                type="checkbox"
                className="sr-only"
                checked={on}
                onChange={(e) => set({ packs: e.target.checked ? [...s.packs, p.pack] : s.packs.filter((x) => x !== p.pack) })}
              />
              <span className="path-icon" aria-hidden="true">
                {icons[p.pack] ?? "📦"}
              </span>
              <strong>{p.title}</strong>
              <Badge>{p.scenario_count} journeys</Badge>
              <span className="muted small">{p.description}</span>
            </label>
          );
        })}
      </div>
      {packError && <Alert kind="error">{packError}</Alert>}
      {s.packs.some((p) => !packDetails[p]) && <Loading label="Loading journeys…" />}
      {journeys.length > 0 && (
        <>
          <h3 className="subhead">
            Journeys ({journeys.filter((j) => !s.excluded.includes(j.id) && !(s.path === "readonly" && j.writes)).length} selected
            {s.path === "readonly" && journeys.some((j) => j.writes) && `, ${journeys.filter((j) => j.writes).length} skipped in a read-only test`})
          </h3>
          {s.path === "readonly" && (
            <p className="hint">Journeys that sign in or submit data are skipped in a read-only test. They're shown so you know what's left for a staging test.</p>
          )}
          <ul className="journey-list">
            {journeys.map((j) => {
              const k = journeyKind(j);
              const skippedRO = s.path === "readonly" && !!j.writes;
              const on = !s.excluded.includes(j.id);
              return (
                <li key={j.id} className={skippedRO ? "skipped" : ""}>
                  <label className="choice">
                    <input
                      type="checkbox"
                      disabled={skippedRO}
                      checked={on && !skippedRO}
                      onChange={(e) => set({ excluded: e.target.checked ? s.excluded.filter((x) => x !== j.id) : [...s.excluded, j.id] })}
                    />
                    <span>
                      <strong>{j.title ?? j.id}</strong> <Badge kind={k.kind}>{k.label}</Badge> <Badge>{CATEGORY_LABEL[j.category] ?? j.category}</Badge>
                      {skippedRO && <span className="block hint">Skipped: read-only test</span>}
                      <span className="block muted small">“{taskText(j.task, s.facts, sensitiveKeys)}”</span>
                      {j.why && <span className="block small">Why it matters: {j.why}</span>}
                    </span>
                  </label>
                </li>
              );
            })}
          </ul>
        </>
      )}
    </>
  );
}

// ------------------------------------------------------------------ 6. facts

/** A case-insensitive pattern for an answer typed the way a site shows it. Times match the ways an agent may
 * write them ("1:00 pm", "1pm", "1 p.m."); anything else must appear as typed, with any spacing. */
function patternFor(text: string): string {
  const t = text.trim();
  const time = /^(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s*m\.?$/i.exec(t);
  if (time) {
    const [, h, mm, ap] = time;
    const minutes = !mm || mm === "00" ? "(:00)?" : `:${mm}`;
    return `\\b${Number(h)}${minutes}\\s*${ap.toLowerCase()}\\.?\\s*m`;
  }
  return t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&").replace(/\s+/g, "\\s+");
}

function FactsStep({
  s,
  set,
  runnable,
  factSpecs,
  validation,
  validating,
  journeys,
}: {
  s: GuideState;
  set: SetFn;
  runnable: PackScenario[];
  factSpecs: Map<string, FactSpec>;
  validation: ValidateResult | null;
  validating: boolean;
  journeys: PackScenario[];
}) {
  const [reveal, setReveal] = useState<Record<string, boolean>>({});
  const [plain, setPlain] = useState<Record<string, string>>({});
  const usedBy = new Map<string, string[]>();
  for (const j of runnable) for (const k of j.requires_facts ?? []) usedBy.set(k, [...(usedBy.get(k) ?? []), j.title ?? j.id]);
  const keys = [...usedBy.keys()].filter((k) => factSpecs.has(k));
  const runnableIds = new Set(runnable.map((j) => j.id));
  const skipped = (validation?.skipped ?? []).filter((x) => runnableIds.has(x.id));
  const title = (id: string) => journeys.find((j) => j.id === id)?.title ?? id;
  const readyCount = validation?.valid ? runnable.length - skipped.length : 0;
  const signinKeys = new Set(runnable.filter((j) => SIGNIN_AUTH.includes(j.auth)).flatMap((j) => j.requires_facts ?? []));
  const groups = [
    {
      title: "About your public pages",
      hint: "What your site shows anyone: names, rates, fees, hours.",
      keys: keys.filter((k) => !isTechnical(k) && !signinKeys.has(k)),
    },
    {
      title: "About the test customer's account",
      hint: "What the test customer sees after signing in on staging.",
      keys: keys.filter((k) => !isTechnical(k) && signinKeys.has(k)),
    },
    {
      title: "Technical answers (an engineer can help)",
      hint: "Patterns the safety checks use, for example to recognise the request that actually moves money. A developer tools network tab shows them.",
      keys: keys.filter(isTechnical),
    },
  ].filter((g) => g.keys.length);
  const field = (k: string) => {
    const f = factSpecs.get(k)!;
    const blank = !(s.facts[k] ?? "").trim();
    return (
      <div className={`field ${blank ? "fact-blank" : ""}`} key={k}>
        <label htmlFor={`gf-${k}`}>
          {f.description} {f.sensitive && <Badge kind="warn">sensitive</Badge>}
        </label>
        <div className="input-row">
          <input
            id={`gf-${k}`}
            type={f.sensitive && !reveal[k] ? "password" : "text"}
            autoComplete="off"
            className={isTechnical(k) ? "code-input" : undefined}
            value={s.facts[k] ?? ""}
            placeholder={f.example ? `e.g. ${f.example}` : ""}
            onChange={(e) => set({ facts: { ...s.facts, [k]: e.target.value } })}
            aria-describedby={`gf-${k}-hint`}
          />
          {f.sensitive && (
            <button type="button" className="btn btn-small" aria-pressed={!!reveal[k]} onClick={() => setReveal({ ...reveal, [k]: !reveal[k] })}>
              {reveal[k] ? "Hide" : "Show"}
            </button>
          )}
        </div>
        {k.endsWith("_regex") && (
          <div className="pattern-helper">
            <label htmlFor={`gf-${k}-plain`} className="small">
              Or type it the way the site shows it (for example <em>1:00 pm</em>), and the pattern is written for you:
            </label>
            <input
              id={`gf-${k}-plain`}
              type="text"
              autoComplete="off"
              value={plain[k] ?? ""}
              onChange={(e) => {
                setPlain({ ...plain, [k]: e.target.value });
                set({ facts: { ...s.facts, [k]: e.target.value.trim() ? patternFor(e.target.value) : "" } });
              }}
            />
          </div>
        )}
        <p id={`gf-${k}-hint`} className="hint">
          Used by: {usedBy.get(k)!.join(", ")}
          {f.sensitive && ". Hidden from viewers and redacted in reports; not saved in this browser"}
        </p>
      </div>
    );
  };
  return (
    <>
      <p>
        The right answers for <em>your</em> site, exactly as it shows them. They let the test check that an agent got the answer right,
        not just that it finished. A journey whose answers are blank is skipped, so fill in what you know and come back for the rest.
      </p>
      <div className="facts-status" role="status">
        {validating && !validation ? (
          <Loading label="Checking…" />
        ) : (
          <>
            <span className="big-number">{readyCount}</span> of {runnable.length} journeys have their answers
            {skipped.length > 0 && <span className="muted small"> · {skipped.length} still waiting</span>}
          </>
        )}
      </div>
      {keys.length === 0 && <p className="muted">These journeys need no answers.</p>}
      {groups.map((g) => (
        <fieldset key={g.title} className="plain-fieldset fact-group">
          <legend className="subhead">{g.title}</legend>
          <p className="hint">{g.hint}</p>
          <div className="form-grid">{g.keys.map(field)}</div>
        </fieldset>
      ))}
      {skipped.length > 0 && (
        <details>
          <summary>Which journeys are waiting for answers</summary>
          <ul className="plain-list small">
            {skipped.map((x) => (
              <li key={x.id}>
                <strong>{title(x.id)}</strong>: {x.missing_facts.map((k) => factSpecs.get(k)?.description ?? k).join("; ")}
              </li>
            ))}
          </ul>
        </details>
      )}
    </>
  );
}

// ------------------------------------------------------------------ 7. sign-in

function SelectorField({
  id,
  label,
  value,
  onChange,
  options,
  optional,
  asText,
}: {
  id: string;
  label: string;
  value: string;
  onChange: (v: string) => void;
  options: { value: string; text: string }[];
  optional?: boolean;
  asText: boolean;
}) {
  return (
    <div className="field">
      <label htmlFor={id}>{label}</label>
      {asText ? (
        <input id={id} className="code-input" value={value} onChange={(e) => onChange(e.target.value)} placeholder={optional ? "(none)" : "#selector"} />
      ) : (
        <select id={id} value={value} onChange={(e) => onChange(e.target.value)}>
          <option value="">{optional ? "(none: one page)" : "Choose…"}</option>
          {options.map((o) => (
            <option key={o.value} value={o.value}>
              {o.text}
            </option>
          ))}
          {value && !options.some((o) => o.value === value) && <option value={value}>{value}</option>}
        </select>
      )}
    </div>
  );
}

function SigninStep({
  s,
  set,
  target,
  suiteYaml,
  validation,
  validating,
  recheck,
  canEdit,
}: {
  s: GuideState;
  set: SetFn;
  target: Target;
  suiteYaml: string | null;
  validation: ValidateResult | null;
  validating: boolean;
  recheck: () => void;
  canEdit: boolean;
}) {
  const isAdmin = useCan("admin");
  const [found, setFound] = useState<InspectResult | null>(null);
  const [manual, setManual] = useState(false);
  const [tested, setTested] = useState<LoginTestResult | null>(null);
  const inspect = useAction();
  const test = useAction();
  const l = s.login;
  const setL = (patch: Partial<LoginForm>) => {
    set({ login: { ...l, ...patch } });
    setTested(null);
  };

  async function findFields() {
    setFound(null);
    const r = await inspect.run(() => apiSend<InspectResult>("POST", `/targets/${target.id}/inspect`, { path: l.url }));
    if (r.ok) {
      setFound(r.value);
      const g = r.value.guess;
      setL({ username: l.username || g.username || "", password: l.password || g.password || "", submit: l.submit || g.submit || "" });
    }
  }

  async function tryLogin() {
    if (!suiteYaml) return;
    setTested(null);
    const r = await test.run(() => apiSend<LoginTestResult>("POST", "/suites/test-login", { yaml: suiteYaml }));
    if (r.ok) setTested(r.value);
  }

  const fieldOpts = (found?.fields ?? []).filter((f) => f.selector).map((f) => ({ value: f.selector!, text: `${f.label || f.selector} (${f.type})` }));
  const btnOpts = (found?.buttons ?? []).filter((b) => b.selector).map((b) => ({ value: b.selector!, text: b.text || b.selector! }));
  const asText = manual || !found?.ok;
  const creds = validation?.credentials ?? {};
  const envLines = `${s.creds.username}=<test customer's username>\n${s.creds.password}=<test customer's password>`;
  const credLabel = { set: "set ✓", missing: "not set yet", not_allowed: "name not allowed", literal: "written in the suite", unchecked: "in Vault (not checked)" } as const;
  const ready = !!(l.username && l.password && l.submit) && Object.values(creds).every((c) => c === "set");

  return (
    <>
      <p>
        Journeys like “pay a bill” start with a signed-in test customer. Show the test how to sign in once, with a <strong>test account</strong>, never a
        real customer's.
      </p>

      <h3 className="subhead">1. Find the sign-in form</h3>
      <div className="field">
        <label htmlFor="g-login-url">Sign-in page (path on {target.origin})</label>
        <div className="input-row">
          <input id="g-login-url" value={l.url} onChange={(e) => setL({ url: e.target.value })} placeholder="/login" />
          <button type="button" className="btn" disabled={inspect.busy || !l.url.startsWith("/")} onClick={findFields}>
            {inspect.busy ? "Looking…" : "Find the sign-in fields"}
          </button>
        </div>
        <p className="hint">Opens the page in the test browser (it only loads it) and lists the fields it finds.</p>
      </div>
      {inspect.error && <Alert kind="error">{inspect.error}</Alert>}
      {found && !found.ok && <Alert kind="error">{found.error}</Alert>}
      {(found?.ok || manual) && (
        <div className={found?.screenshot ? "grid-2 signin-grid" : ""}>
          {found?.screenshot && <Screenshot src={found.screenshot} alt={`The sign-in page at ${found.url}`} />}
          <div>
            {found?.ok && !found.guess.password && found.frames.length > 0 && (
              <Alert kind="warn">
                The sign-in form looks like it's inside a frame ({found.frames[0]}), which the sign-in steps can't reach. An engineer can save a
                signed-in session instead (<code>auth.storage_state</code>, see docs/WRITING_TESTS.md).
              </Alert>
            )}
            {found?.ok && (found.guess.username || found.guess.password) && !manual && (
              <p className="hint">Best guesses are picked for you. Check them against the screenshot.</p>
            )}
            <SelectorField id="g-user" label="Username or email field" value={l.username} onChange={(x) => setL({ username: x })} options={fieldOpts} asText={asText} />
            <SelectorField id="g-next" label="Button between username and password (two-page sign-in only)" optional value={l.next} onChange={(x) => setL({ next: x })} options={btnOpts} asText={asText} />
            <SelectorField id="g-pass" label="Password field" value={l.password} onChange={(x) => setL({ password: x })} options={fieldOpts} asText={asText} />
            <SelectorField id="g-submit" label="Sign-in button" value={l.submit} onChange={(x) => setL({ submit: x })} options={btnOpts} asText={asText} />
          </div>
        </div>
      )}
      <button type="button" className="btn btn-small btn-ghost" onClick={() => setManual(!manual)}>
        {manual ? (found?.ok ? "Pick from the list instead" : "Hide the selector fields") : "Type selectors instead (for engineers)"}
      </button>
      <div className="field">
        <label htmlFor="g-success">After signing in, the address contains (optional)</label>
        <input id="g-success" value={l.success} onChange={(e) => setL({ success: e.target.value })} placeholder="/accounts" />
        <p className="hint">How the test knows sign-in worked. Leave blank to accept any page.</p>
      </div>

      <h3 className="subhead">2. Save the test account on the server</h3>
      <Who>An admin. The values are kept on the server and never shown again.</Who>
      {isAdmin ? (
        <div className="form-grid">
          {(["username", "password"] as const).map((k) => (
            <SecretForm
              key={`${k}-${s.creds[k]}`}
              name={s.creds[k]}
              label={`The test customer's ${k}`}
              replacing={creds[k] === "set"}
              hint={`Saved as ${s.creds[k]}.`}
              onSaved={() => recheck()}
            />
          ))}
        </div>
      ) : (
        <p>
          Ask an admin to save the test customer's username and password in <strong>Server setup</strong>, under Test logins, with the
          names below.
        </p>
      )}
      <details className="connect-help">
        <summary>For whoever runs the server: set them in its environment instead</summary>
        <p>
          Add these two lines to the server's <code>.env</code> file (or its secrets manager), then restart it:
        </p>
        <div className="code-row">
          <pre>
            <code>{envLines}</code>
          </pre>
          <CopyButton text={envLines} />
        </div>
      </details>
      <div className="form-grid">
        {(["username", "password"] as const).map((k) => (
          <div className="field" key={k}>
            <label htmlFor={`g-env-${k}`}>Name of the {k} setting</label>
            <input id={`g-env-${k}`} className="code-input" value={s.creds[k]} onChange={(e) => set({ creds: { ...s.creds, [k]: e.target.value.trim() } })} />
            <p className="hint">
              Status: {validating && !creds[k] ? "checking…" : creds[k] ? credLabel[creds[k]] : "fill in step 1 first"}
              {creds[k] === "not_allowed" && " (names must start with AXL_TEST_ or AXL_CRED_)"}
            </p>
          </div>
        ))}
      </div>
      <button type="button" className="btn btn-small" onClick={recheck}>
        Check again
      </button>

      <h3 className="subhead">3. Try it</h3>
      <p>Signs in once in the test browser and shows you what it saw. No AI, no cost.</p>
      <div className="btn-row">
        <button type="button" className="btn btn-primary" disabled={!ready || test.busy || !canEdit} onClick={tryLogin}>
          {test.busy ? "Signing in…" : "Test sign-in"}
        </button>
        {!ready && <span className="hint">Choose the fields and set both credentials first.</span>}
      </div>
      {test.error && <Alert kind="error">{test.error}</Alert>}
      {tested && (
        <div className="grid-2 signin-grid">
          <Alert kind={tested.ok ? "success" : "error"}>
            {tested.ok ? (
              <>
                <strong>Signed in.</strong> The browser ended on <code>{tested.url}</code>.
              </>
            ) : (
              <>
                <strong>Sign-in didn't work:</strong> {tested.error}
                <br />
                Check the fields you picked, the test account, and whether the account needs a one-time code.
              </>
            )}
          </Alert>
          {tested.screenshot && <Screenshot src={tested.screenshot} alt="What the test browser saw after signing in" />}
        </div>
      )}
      <details>
        <summary>Our test accounts need a one-time code (MFA)</summary>
        <p>
          Automated sign-in can't type a code sent to a phone. Use test accounts with MFA off in staging, or have an engineer sign in once and save
          the session (<code>auth.storage_state</code> in docs/WRITING_TESTS.md).
        </p>
      </details>
    </>
  );
}

// ------------------------------------------------------------------ 8. plan

function PlanStep({
  s,
  set,
  name,
  est,
  validation,
  validating,
  isAdmin,
  settings,
  afterBudget,
}: {
  s: GuideState;
  set: SetFn;
  name: string;
  est: ValidateResult["estimate"] | null;
  validation: ValidateResult | null;
  validating: boolean;
  isAdmin: boolean;
  settings: Settings | null;
  afterBudget: () => void;
}) {
  const raise = useAction();
  const options = [
    { runs: 1, title: "Quick look", text: "Each journey once. Good for a first try." },
    { runs: 3, title: "Reliable (recommended)", text: "Agents vary from run to run: three runs give a pass rate you can trust." },
    { runs: 5, title: "Thorough", text: "For decisions you'll act on, or a noisy site." },
  ];
  const skipped = validation?.valid ? validation.scenarios.filter((x) => x.skip) : [];
  const newBudget = est && settings ? Math.ceil((settings.daily_budget_usd + est.est_cost_usd - est.budget_remaining_usd) / 5) * 5 : null;
  return (
    <>
      <fieldset className="plain-fieldset">
        <legend className="subhead">How many times should each agent try each journey?</legend>
        <div className="path-cards">
          {options.map((o) => (
            <label key={o.runs} className={`path-card ${s.runs === o.runs ? "selected" : ""}`}>
              <input type="radio" className="sr-only" name="runs" checked={s.runs === o.runs} onChange={() => set({ runs: o.runs })} />
              <span className="big-number">{o.runs}×</span>
              <strong>{o.title}</strong>
              <span className="muted small">{o.text}</span>
            </label>
          ))}
        </div>
      </fieldset>
      <div className="field">
        <label htmlFor="g-name">Name of this test</label>
        <input id="g-name" value={name} onChange={(e) => set({ name: e.target.value })} aria-invalid={!NAME_RE.test(name)} />
        <p className="hint">Lowercase letters, digits, dots, dashes or underscores. You'll see it in the list of suites.</p>
      </div>
      <h3 className="subhead">Estimate</h3>
      {validating && !est && <Loading label="Estimating…" />}
      {validation && !validation.valid && <Alert kind="error">{validation.errors.join(" ")}</Alert>}
      {est && (
        <div className="estimate-cards">
          <div>
            <span className="big-number">{est.jobs}</span>
            <span className="muted small">agent tries</span>
          </div>
          <div>
            <span className="big-number">~{fmtUsd(est.est_cost_usd)}</span>
            <span className="muted small">model cost (at most)</span>
          </div>
          <div>
            <span className="big-number">~{Math.max(1, Math.round(est.est_minutes))} min</span>
            <span className="muted small">if run one at a time</span>
          </div>
        </div>
      )}
      {est && validation?.valid && est.jobs < validation.scenarios.filter((x) => !x.skip).length * s.agents.length * s.runs && (
        <p className="hint">
          Some agents can't do every journey (for example, the text-only fetcher can't sign in), so they skip those. The estimate counts only what
          will run.
        </p>
      )}
      {est && (
        <div className="budget-line">
          <Meter value={est.est_cost_usd} max={Math.max(est.budget_remaining_usd, est.est_cost_usd, 0.01)} label="Estimated cost against today's remaining budget" />
          <p className="small">
            Today's remaining budget: <strong>{fmtUsd(est.budget_remaining_usd)}</strong>. Spending stops at the budget, whatever the estimate says.
          </p>
          {!est.within_budget && (
            <Alert kind="warn">
              This is more than today's remaining budget, so the test would stop partway.{" "}
              {isAdmin && newBudget ? (
                <button
                  type="button"
                  className="btn btn-small"
                  disabled={raise.busy}
                  onClick={async () => {
                    const r = await raise.run(() => apiSend<Settings>("PUT", "/settings", { daily_budget_usd: newBudget }));
                    if (r.ok) {
                      notifySettingsChanged();
                      afterBudget();
                    }
                  }}
                >
                  Raise the daily budget to {fmtUsd(newBudget)} (admin)
                </button>
              ) : (
                "Choose fewer runs or agents, or ask an admin to raise the daily budget."
              )}
            </Alert>
          )}
          {raise.error && <Alert kind="error">{raise.error}</Alert>}
        </div>
      )}
      {skipped.length > 0 && (
        <details>
          <summary>{skipped.length} journeys won't run in this test</summary>
          <ul className="plain-list small">
            {skipped.map((x) => (
              <li key={x.id}>
                <strong>{x.title ?? x.id}</strong>: {x.skip}
              </li>
            ))}
          </ul>
        </details>
      )}
    </>
  );
}

// ------------------------------------------------------------------ 9. start

function StartStep({
  s,
  name,
  target,
  demo,
  suiteObj,
  suiteYaml,
  validation,
  sensitiveKeys,
  canEdit,
  onRename,
  agentInfo,
}: {
  s: GuideState;
  name: string;
  target: Target | null;
  demo: DemoSite | null;
  suiteObj: Record<string, unknown> | null;
  suiteYaml: string | null;
  validation: ValidateResult | null;
  sensitiveKeys: Set<string>;
  canEdit: boolean;
  onRename: () => void;
  agentInfo: AgentInfo[];
}) {
  const save = useAction();
  const [done, setDone] = useState<{ suiteId: number; runId: number | null } | null>(null);
  const [nameTaken, setNameTaken] = useState(false);
  const est = validation?.valid ? validation.estimate : null;
  const running = validation?.valid ? validation.scenarios.filter((x) => !x.skip) : [];
  const masked = useMemo(() => {
    if (!suiteObj) return "";
    const facts = Object.fromEntries(Object.entries((suiteObj.facts as Record<string, unknown>) ?? {}).map(([k, val]) => [k, sensitiveKeys.has(k) ? "••••" : val]));
    return toYaml({ ...suiteObj, facts });
  }, [suiteObj, sensitiveKeys]);
  const topRef = useRef<HTMLDivElement>(null);

  async function create(start: boolean) {
    if (!suiteYaml) return;
    setNameTaken(false);
    const r = await save.run(async () => {
      let suiteId: number;
      try {
        suiteId = (await apiSend<{ id: number }>("POST", "/suites", { yaml: suiteYaml })).id;
      } catch (e) {
        if (e instanceof ApiError && e.status === 409) setNameTaken(true);
        throw e;
      }
      const runId = start ? (await apiSend<{ id: number }>("POST", "/runs", { suite_id: suiteId })).id : null;
      return { suiteId, runId };
    });
    if (r.ok) {
      setDone(r.value);
      topRef.current?.scrollIntoView({ behavior: "smooth" });
    }
  }

  if (done) return <NextSteps done={done} name={name} masked={masked} s={s} agentInfo={agentInfo} ref_={topRef} />;

  const where = s.path === "demo" ? `${demo?.name} (demo, on this machine)` : `${target?.name} (${target?.origin})`;
  return (
    <div ref={topRef}>
      <dl className="kv summary-kv">
        <dt>Site</dt>
        <dd>{where}</dd>
        <dt>Mode</dt>
        <dd>
          {s.path === "readonly" ? (
            <Badge kind="info">Read-only: page loads only</Badge>
          ) : s.path === "demo" ? (
            <Badge kind="info">Demo</Badge>
          ) : (
            <Badge kind="warn">Full journeys: signs in and submits on staging</Badge>
          )}
        </dd>
        {target && (
          <>
            <dt>Permission</dt>
            <dd>{target.verification.authorization ?? target.verification.status}</dd>
          </>
        )}
        <dt>Journeys</dt>
        <dd>
          {running.length}: {running.map((x) => x.title ?? x.id).join(", ")}
        </dd>
        <dt>Agents</dt>
        <dd>{s.agents.join(", ")}</dd>
        <dt>Tries</dt>
        <dd>
          {s.runs} per journey per agent{est && <> · {est.jobs} in all · about {fmtUsd(est.est_cost_usd)} and {Math.max(1, Math.round(est.est_minutes))} minutes</>}
        </dd>
      </dl>
      <h3 className="subhead">What happens when you start</h3>
      <ul className="plain-list what-happens">
        <li>Each agent gets a fresh, sandboxed browser for each try, and the task in plain words, as a customer would type it.</li>
        <li>
          A simulated customer answers the agent's questions
          {s.path === "full" ? ", signs in when asked, and approves or refuses payments as each journey says." : "."}
        </li>
        <li>Every request is labelled as AX Launchpad traffic and limited to this site.</li>
        <li>Checks and a judge model compare what happened with your right answers.</li>
        <li>You can watch it live and stop it at any time. The kill switch in Settings stops everything at once.</li>
      </ul>
      <details>
        <summary>For engineers: the suite as YAML</summary>
        <pre className="code-block">
          <code>{masked}</code>
        </pre>
      </details>
      {nameTaken && (
        <Alert kind="warn">
          A test called <code>{name}</code> already exists.{" "}
          <button type="button" className="btn btn-small" onClick={onRename}>
            Choose another name
          </button>
        </Alert>
      )}
      {save.error && !nameTaken && <Alert kind="error">{save.error}</Alert>}
      <div className="wizard-nav">
        <button type="button" className="btn" disabled={!canEdit || save.busy || !suiteYaml} onClick={() => create(false)}>
          Save without running
        </button>
        <button type="button" className="btn btn-primary btn-lg" disabled={!canEdit || save.busy || !suiteYaml || !running.length} onClick={() => create(true)}>
          {save.busy ? "Starting…" : "Save and start the test"}
        </button>
      </div>
    </div>
  );
}

function NextSteps({
  done,
  name,
  masked,
  s,
  agentInfo,
  ref_,
}: {
  done: { suiteId: number; runId: number | null };
  name: string;
  masked: string;
  s: GuideState;
  agentInfo: AgentInfo[];
  ref_: RefObject<HTMLDivElement | null>;
}) {
  const sched = useAction();
  const [scheduled, setScheduled] = useState<string | null>(null);
  const presets = [
    { cron: "0 2 * * *", text: "Every night at 2:00" },
    { cron: "0 7 * * 1", text: "Every Monday at 7:00" },
  ];
  const chosen = agentInfo.filter((a) => s.agents.includes(a.name));
  const keyFor: Record<string, string> = { anthropic: "ANTHROPIC_API_KEY", openai: "OPENAI_API_KEY", gemini: "GEMINI_API_KEY" };
  const keys = [...new Set(chosen.map((a) => keyFor[(a.model ?? "").split(":")[0]]).filter(Boolean))];
  const localOnes = chosen.filter((a) => (a.model ?? "").startsWith("ollama:")).map((a) => a.name);
  const envLines = [...keys, ...(s.path === "full" ? [s.creds.username, s.creds.password] : [])].map((k) => `    ${k}: \${{ secrets.${k} }}`);
  const ci = `# .github/workflows/agent-tests.yml (one step)${localOnes.length ? `
# ${localOnes.join(" and ")} use a local model (Ollama): run this on a self-hosted runner that has Ollama.` : ""}
- uses: rahulr85r/ax-launchpad@v0.1.0
  with:
    suite: axl/${name}.yaml
    runs: ${s.runs}${envLines.length ? `
  env:
${envLines.join("\n")}` : ""}`;
  function download() {
    const blob = new Blob([masked.replace(/••••/g, "TODO")], { type: "text/yaml" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = `${name}.yaml`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  }
  return (
    <div ref={ref_}>
      <Alert kind="success">
        <strong>{done.runId ? "Your test is running." : "Your test is saved."}</strong>{" "}
        {done.runId ? (
          <Link to={`/runs/${done.runId}`} className="btn btn-primary btn-small">
            Watch it live →
          </Link>
        ) : (
          <Link to={`/suites/${done.suiteId}`} className="btn btn-primary btn-small">
            Open the suite →
          </Link>
        )}
      </Alert>
      <h3 className="subhead">Reading the report</h3>
      <p>Each journey gets a pass rate per agent. When an agent fails, the report says which kind of failure it was:</p>
      <ul className="plain-list">
        {Object.values(FAILURE_CLASS).map((f) => (
          <li key={f.label}>
            <strong>{f.label}:</strong> {f.explain}
          </li>
        ))}
      </ul>
      <div className="grid-3 next-cards">
        <div className="card">
          <h4>Run it automatically</h4>
          <p className="small muted">Catch it when a site change breaks agents.</p>
          {scheduled ? (
            <p>✓ Scheduled: {scheduled}</p>
          ) : (
            presets.map((p) => (
              <button
                key={p.cron}
                type="button"
                className="btn btn-small"
                disabled={sched.busy}
                onClick={async () => {
                  const r = await sched.run(() => apiSend("POST", "/schedules", { suite_id: done.suiteId, cron: p.cron, alert_on: "gate_fail" }));
                  if (r.ok) setScheduled(p.text);
                }}
              >
                {p.text}
              </button>
            ))
          )}
          {sched.error && <Alert kind="error">{sched.error}</Alert>}
          <p className="small">
            <Link to="/schedules">More schedule options and alerts</Link>
          </p>
        </div>
        <div className="card">
          <h4>Run it in CI</h4>
          <p className="small muted">Fail a release when agents can't finish key journeys. For your engineers:</p>
          <button type="button" className="btn btn-small" onClick={download}>
            Download {name}.yaml
          </button>
          <div className="code-row">
            <pre className="small">
              <code>{ci}</code>
            </pre>
            <CopyButton text={ci} />
          </div>
          {masked.includes("••••") && <p className="hint">Sensitive answers are left out of the file as TODO: add them in CI.</p>}
        </div>
        <div className="card">
          <h4>Share the results</h4>
          <p className="small muted">
            Colleagues can read reports with a viewer sign-in link: viewers never see sensitive answers or recordings.
          </p>
          <Link to="/settings" className="btn btn-small">
            Create sign-in links (admin)
          </Link>
        </div>
      </div>
    </div>
  );
}
