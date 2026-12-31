// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { useEffect, useRef, useState } from "react";
import { apiSend, signInLink, type AgentInfo, type BudgetInfo, type Role, type Settings as SettingsT, type TokenInfo } from "../api";
import { notifySettingsChanged, useAction, useApi, useCan, useDocumentTitle } from "../hooks";
import {
  Alert,
  Badge,
  BaselineBadge,
  BarChart,
  ConfirmDialog,
  CopyButton,
  Empty,
  ErrorBox,
  Loading,
  Meter,
  Modal,
  PageHeader,
  Section,
  fmtDate,
  fmtUsd,
} from "../components/ui";

const ROLES: { role: Role; explain: string }[] = [
  { role: "viewer", explain: "Read dashboards, runs and reports" },
  { role: "runner", explain: "Viewer + start and cancel runs (good for CI)" },
  { role: "editor", explain: "Runner + manage targets, suites and schedules" },
  { role: "admin", explain: "Everything, including settings, tokens and the kill switch" },
];

/** Settings compared without the kill switch, which has its own control and is never part of the form save. */
function sameSettings(a: SettingsT, b: SettingsT): boolean {
  const { kill_switch: _a, ...ra } = a;
  const { kill_switch: _b, ...rb } = b;
  void _a;
  void _b;
  return JSON.stringify(ra) === JSON.stringify(rb);
}

function KillSwitch({ enabled, onChanged }: { enabled: boolean; onChanged: () => void }) {
  const [open, setOpen] = useState(false);
  const [done, setDone] = useState<string | null>(null);
  const { busy, error, run } = useAction();
  return (
    <Section title="Kill switch" id="kill-switch">
      <div className={`killswitch ${enabled ? "on" : ""}`}>
        <div>
          <p>
            <strong>Status: {enabled ? "ON — all testing is stopped" : "off"}</strong>
          </p>
          <p className="muted">
            Turning it on stops every new job immediately and aborts running jobs at their next step — across all suites, schedules
            and CI. Use it if tests are affecting a site in a way they shouldn't.
          </p>
          {done && (
            <p role="status">
              <strong>{done}</strong>
            </p>
          )}
        </div>
        <button type="button" className={`btn btn-lg ${enabled ? "" : "btn-danger"}`} onClick={() => setOpen(true)}>
          {enabled ? "Turn kill switch off" : "Stop all testing"}
        </button>
      </div>
      <ConfirmDialog
        open={open}
        title={enabled ? "Resume testing?" : "Stop all testing now?"}
        danger={!enabled}
        busy={busy}
        confirmLabel={enabled ? "Turn off kill switch" : "Stop all testing"}
        message={
          <>
            <p>
              {enabled
                ? "New runs can start again and schedules run at their next time. Runs the kill switch cancelled are not resumed: start them again if you need them."
                : "Every queued and running run is cancelled (running jobs stop at their next step), and no new jobs start until an admin turns this off."}
            </p>
            {error && <Alert kind="error">{error}</Alert>}
          </>
        }
        onCancel={() => setOpen(false)}
        onConfirm={async () => {
          const r = await run(() => apiSend<{ kill_switch: boolean; runs_cancelled: number }>("POST", "/kill-switch", { enabled: !enabled }));
          if (r.ok) {
            setOpen(false);
            const n = r.value.runs_cancelled ?? 0;
            setDone(
              r.value.kill_switch
                ? `Kill switch on. Cancelled ${n} run${n === 1 ? "" : "s"}.`
                : "Kill switch off. New runs can start again.",
            );
            onChanged();
            notifySettingsChanged();
          }
        }}
      />
    </Section>
  );
}

function Tokens() {
  const { data, error, loading, reload } = useApi<TokenInfo[]>("/tokens");
  const [name, setName] = useState("");
  const [role, setRole] = useState<Role>("runner");
  const [created, setCreated] = useState<{ name: string; token: string } | null>(null);
  const [revoke, setRevoke] = useState<TokenInfo | null>(null);
  const create = useAction();
  const rev = useAction();
  return (
    <Section title="API tokens" id="tokens">
      <p className="muted">
        Each person, CI pipeline or integration should have its own token so the audit log shows who did what. Tokens are shown
        once — store them in your secrets manager.
      </p>
      <form
        className="form-grid form-inline"
        onSubmit={async (e) => {
          e.preventDefault();
          const r = await create.run(() => apiSend<{ id: number; token: string }>("POST", "/tokens", { name: name.trim(), role }));
          if (r.ok) {
            setCreated({ name: name.trim(), token: r.value.token });
            setName("");
            reload();
          }
        }}
      >
        <div className="field">
          <label htmlFor="tok-name">Name</label>
          <input id="tok-name" value={name} onChange={(e) => setName(e.target.value)} placeholder="github-actions" required />
        </div>
        <div className="field">
          <label htmlFor="tok-role">Role</label>
          <select id="tok-role" value={role} onChange={(e) => setRole(e.target.value as Role)} aria-describedby="tok-role-hint">
            {ROLES.map((r) => (
              <option key={r.role} value={r.role}>
                {r.role}
              </option>
            ))}
          </select>
          <p id="tok-role-hint" className="hint">
            {ROLES.find((r) => r.role === role)?.explain}
          </p>
        </div>
        <div>
          <button type="submit" className="btn btn-primary" disabled={create.busy || !name.trim()}>
            {create.busy ? "Creating…" : "Create token"}
          </button>
        </div>
      </form>
      {create.error && <Alert kind="error">{create.error}</Alert>}
      {loading && !data ? (
        <Loading />
      ) : error && !data ? (
        <ErrorBox error={error} onRetry={reload} />
      ) : !data || data.length === 0 ? (
        <Empty title="No tokens" />
      ) : (
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr>
                <th scope="col">Name</th>
                <th scope="col">Role</th>
                <th scope="col">Created</th>
                <th scope="col">Last used</th>
                <th scope="col">State</th>
                <th scope="col">
                  <span className="sr-only">Actions</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {data.map((t) => (
                <tr key={t.id}>
                  <th scope="row">{t.name}</th>
                  <td>{t.role}</td>
                  <td>{fmtDate(t.created_at)}</td>
                  <td>{fmtDate(t.last_used_at)}</td>
                  <td>{t.revoked ? <Badge>revoked</Badge> : <Badge kind="good">active</Badge>}</td>
                  <td>
                    {!t.revoked && (
                      <button type="button" className="btn btn-small btn-danger-ghost" onClick={() => setRevoke(t)}>
                        Revoke
                      </button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <Modal
        open={created !== null}
        title={`Token for ${created?.name ?? ""}`}
        onClose={() => setCreated(null)}
        footer={
          <button type="button" className="btn btn-primary" onClick={() => setCreated(null)}>
            I've stored it
          </button>
        }
      >
        <Alert kind="warn">Copy it now. It won't be shown again.</Alert>
        <p>
          <strong>For a person:</strong> send them this sign-in link privately. Opening it signs them in.
        </p>
        <div className="code-row">
          <pre>
            <code>{created ? signInLink(created.token) : ""}</code>
          </pre>
          <CopyButton text={created ? signInLink(created.token) : ""} label="Copy link" />
        </div>
        <p>
          <strong>For CI or an integration:</strong> the token on its own.
        </p>
        <div className="code-row">
          <pre>
            <code>{created?.token}</code>
          </pre>
          <CopyButton text={created?.token ?? ""} label="Copy token" />
        </div>
        <p className="hint">
          CI usage: set it as a secret (e.g. <code>AXL_TOKEN</code>) and call the API with <code>Authorization: Bearer $AXL_TOKEN</code>.
        </p>
      </Modal>
      <ConfirmDialog
        open={revoke !== null}
        title="Revoke token?"
        danger
        busy={rev.busy}
        confirmLabel="Revoke token"
        message={
          <>
            <p>
              Anything using <strong>{revoke?.name}</strong> will stop working immediately.
            </p>
            {rev.error && <Alert kind="error">{rev.error}</Alert>}
          </>
        }
        onCancel={() => setRevoke(null)}
        onConfirm={async () => {
          if (!revoke) return;
          const r = await rev.run(() => apiSend("DELETE", `/tokens/${revoke.id}`));
          if (r.ok) {
            setRevoke(null);
            reload();
          }
        }}
      />
    </Section>
  );
}

export default function Settings() {
  useDocumentTitle("Settings");
  const isAdmin = useCan("admin");
  const settingsQ = useApi<SettingsT>("/settings");
  const budgetQ = useApi<BudgetInfo>("/budget");
  const agentsQ = useApi<AgentInfo[]>("/agents");
  const [form, setForm] = useState<SettingsT | null>(null);
  const [newHost, setNewHost] = useState("");
  const [saved, setSaved] = useState(false);
  const [customJudge, setCustomJudge] = useState("");
  const save = useAction();
  const serverCopy = useRef<SettingsT | null>(null);

  useEffect(() => {
    const d = settingsQ.data;
    if (!d) return;
    // A reload (e.g. after the kill switch) must not throw away unsaved edits: only take the server copy
    // when the form still matches what the server had before.
    setForm((cur) => {
      const prev = serverCopy.current;
      serverCopy.current = d;
      if (!cur || !prev || sameSettings(cur, prev)) return d;
      return { ...cur, kill_switch: d.kill_switch };
    });
    if (d.judge_model !== "auto" && d.judge_model !== "none") setCustomJudge((c) => c || d.judge_model);
  }, [settingsQ.data]);

  if (settingsQ.loading && !settingsQ.data) return <Loading />;
  if (settingsQ.error && !settingsQ.data) return <ErrorBox error={settingsQ.error} onRetry={settingsQ.reload} />;
  if (!form || !settingsQ.data) return null;

  const dirty = !sameSettings(form, settingsQ.data);
  const judgeMode = form.judge_model === "auto" || form.judge_model === "none" ? form.judge_model : "custom";
  const set = <K extends keyof SettingsT>(k: K, v: SettingsT[K]) => {
    setSaved(false);
    setForm({ ...form, [k]: v });
  };
  const hostOk = /^(\*\.)?[a-z0-9.-]+(:\d+)?$/i.test(newHost.trim()) && !form.allowlist.includes(newHost.trim().toLowerCase());

  return (
    <>
      <PageHeader title="Settings" subtitle={isAdmin ? "Organisation-wide controls for cost, data handling and safety." : "Read-only — only admins can change settings."} />

      {isAdmin && <KillSwitch enabled={settingsQ.data.kill_switch} onChanged={settingsQ.reload} />}

      <form
        onSubmit={async (e) => {
          e.preventDefault();
          const { kill_switch: _ks, ...body } = form;
          void _ks;
          const r = await save.run(() => apiSend<SettingsT>("PUT", "/settings", body));
          if (r.ok) {
            serverCopy.current = r.value;
            setForm(r.value);
            setSaved(true);
            settingsQ.reload();
            budgetQ.reload();
            notifySettingsChanged();
          }
        }}
      >
        <fieldset disabled={!isAdmin} className="plain-fieldset">
          <Section title="Model budget" id="budget">
            {budgetQ.data && (
              <div className="budget-summary">
                <p>
                  Spent today: <strong>{fmtUsd(budgetQ.data.spent_today_usd)}</strong> of {fmtUsd(budgetQ.data.daily_cap_usd)}
                </p>
                <Meter value={budgetQ.data.spent_today_usd} max={budgetQ.data.daily_cap_usd} label="Daily budget used" />
                <BarChart
                  data={budgetQ.data.history.map((h) => ({ label: h.day, value: h.usd }))}
                  label="Model spend per day, last days"
                  unit="$"
                />
              </div>
            )}
            <div className="form-grid two-col">
              <div className="field">
                <label htmlFor="daily">Daily cap (USD)</label>
                <input
                  id="daily"
                  type="number"
                  min={0}
                  step="0.5"
                  value={form.daily_budget_usd}
                  onChange={(e) => set("daily_budget_usd", Number(e.target.value))}
                  aria-describedby="daily-hint"
                />
                <p id="daily-hint" className="hint">
                  Hard cap across all runs per UTC day. Checked before every model call.
                </p>
              </div>
              <div className="field">
                <label htmlFor="perrun">Per-run cap (USD)</label>
                <input
                  id="perrun"
                  type="number"
                  min={0}
                  step="0.5"
                  value={form.per_run_budget_usd}
                  onChange={(e) => set("per_run_budget_usd", Number(e.target.value))}
                />
              </div>
            </div>
          </Section>

          <Section title="Data handling" id="data">
            <fieldset>
              <legend>Data mode</legend>
              <label className="choice">
                <input type="radio" name="data_mode" checked={form.data_mode === "standard"} onChange={() => set("data_mode", "standard")} />
                <span>
                  <strong>Standard</strong>
                  <span className="block muted">
                    Cloud agents and judges are allowed, using your own API keys. Page content and screenshots are sent to those
                    providers — use synthetic test accounts.
                  </span>
                </span>
              </label>
              <label className="choice">
                <input type="radio" name="data_mode" checked={form.data_mode === "local_only"} onChange={() => set("data_mode", "local_only")} />
                <span>
                  <strong>Local only</strong>
                  <span className="block muted">
                    Only local models (Ollama / Hugging Face) may run as agents or judges. Nothing leaves your environment.
                  </span>
                </span>
              </label>
            </fieldset>
            <label className="choice">
              <input type="checkbox" checked={form.identify_traffic} onChange={(e) => set("identify_traffic", e.target.checked)} />
              <span>
                <strong>Identify test traffic</strong>
                <span className="block muted">
                  Adds an <code>AX-Launchpad-Run</code> header and a user-agent suffix so your SOC recognises tests. We never
                  impersonate another agent's identity.
                </span>
              </span>
            </label>
            <div className="field">
              <label htmlFor="judge">Judge model</label>
              <select
                id="judge"
                value={judgeMode}
                aria-describedby="judge-hint"
                onChange={(e) => {
                  const v = e.target.value;
                  set("judge_model", v === "custom" ? customJudge : v);
                }}
              >
                <option value="auto">auto: a model from a different family than the agent under test</option>
                <option value="none">none: no judge, deterministic checks only</option>
                <option value="custom">a specific model…</option>
              </select>
              {judgeMode === "custom" && (
                <input
                  id="judge-custom"
                  aria-label="Judge model reference"
                  value={form.judge_model}
                  placeholder="anthropic:claude-opus-5-5 or ollama:llama3.2"
                  aria-invalid={form.judge_model.trim() === ""}
                  onChange={(e) => {
                    setCustomJudge(e.target.value);
                    set("judge_model", e.target.value);
                  }}
                />
              )}
              <p id="judge-hint" className="hint">
                {judgeMode === "none" ? (
                  <>
                    <strong>none</strong>: no page content goes to a judge model. Plain-English criteria (<code>expect</code>,{" "}
                    <code>must_not</code>) are marked <em>unjudged</em> and those jobs are flagged for human review; pass or fail
                    rests on the deterministic checks.
                  </>
                ) : judgeMode === "auto" ? (
                  <>
                    <strong>auto</strong> picks a judge from a different model family than the agent under test, to avoid
                    self-preference bias. Choose <strong>none</strong> to run deterministic checks only.
                  </>
                ) : (
                  <>
                    A provider-prefixed model, e.g. <code>anthropic:claude-opus-5-5</code> or <code>ollama:llama3.2</code>.
                  </>
                )}
              </p>
            </div>
            <div className="field">
              <label htmlFor="judge-authority">Judge authority</label>
              <select
                id="judge-authority"
                value={form.judge_authority ?? "auto"}
                onChange={(e) => set("judge_authority", e.target.value as "auto" | "decisive" | "advisory")}
                aria-describedby="judge-authority-hint"
              >
                <option value="auto">auto: cloud judges decide, local judges advise</option>
                <option value="decisive">decisive: a failed criterion fails the run</option>
                <option value="advisory">advisory: judge verdicts only flag runs for review</option>
              </select>
              <p id="judge-authority-hint" className="hint">
                Small local models make unreliable judges. When advisory, deterministic checks decide pass/fail and the
                judge's doubts mark runs as needing review.
              </p>
            </div>
          </Section>

          <Section title="Default agents for new suites" id="default-agents">
            <p className="muted">Pre-selected in the new-suite wizard, and used when a suite lists no agents.</p>
            {agentsQ.data ? (
              <div className="check-grid">
                {agentsQ.data.map((a) => (
                  <label key={a.name} className="inline-check">
                    <input
                      type="checkbox"
                      checked={form.default_agents.includes(a.name)}
                      onChange={(e) =>
                        set("default_agents", e.target.checked ? [...form.default_agents, a.name] : form.default_agents.filter((x) => x !== a.name))
                      }
                    />
                    {a.name} {a.baseline && <BaselineBadge />}
                  </label>
                ))}
              </div>
            ) : (
              <Loading />
            )}
          </Section>

          <Section title="Internal host allowlist" id="allowlist">
            <p className="muted">
              Internal staging hosts with no public DNS can't be verified the normal way. Hosts listed here count as verified. Only
              add hosts your organisation owns.
            </p>
            {form.allowlist.length === 0 ? (
              <p className="muted">No hosts allowlisted.</p>
            ) : (
              <ul className="tag-list">
                {form.allowlist.map((h) => (
                  <li key={h}>
                    <code>{h}</code>
                    <button
                      type="button"
                      className="btn btn-ghost btn-small"
                      aria-label={`Remove ${h} from allowlist`}
                      onClick={() => set("allowlist", form.allowlist.filter((x) => x !== h))}
                    >
                      ✕
                    </button>
                  </li>
                ))}
              </ul>
            )}
            <div className="input-row">
              <label htmlFor="new-host" className="sr-only">
                Host to allowlist
              </label>
              <input id="new-host" value={newHost} onChange={(e) => setNewHost(e.target.value)} placeholder="staging.internal.example" />
              <button
                type="button"
                className="btn"
                disabled={!hostOk}
                onClick={() => {
                  set("allowlist", [...form.allowlist, newHost.trim().toLowerCase()]);
                  setNewHost("");
                }}
              >
                Add host
              </button>
            </div>
          </Section>

          {isAdmin && (
            <div className="sticky-save">
              {save.error && <Alert kind="error">{save.error}</Alert>}
              {saved && !dirty && <Alert kind="success">Settings saved.</Alert>}
              <button type="submit" className="btn btn-primary" disabled={!dirty || save.busy}>
                {save.busy ? "Saving…" : "Save settings"}
              </button>
              {dirty && (
                <button type="button" className="btn" onClick={() => setForm(settingsQ.data)}>
                  Discard changes
                </button>
              )}
            </div>
          )}
        </fieldset>
      </form>

      {isAdmin && <Tokens />}
    </>
  );
}
