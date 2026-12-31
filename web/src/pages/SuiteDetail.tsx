// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { apiSend, type AlertOn, type RunListItem, type Schedule, type SuiteDetail as SuiteDetailT, type SuiteListItem, isActive } from "../api";
import { useAction, useApi, useCan, useDocumentTitle } from "../hooks";
import {
  Alert,
  Badge,
  BaselineBadge,
  CATEGORY_LABEL,
  ConfirmDialog,
  Empty,
  ErrorBox,
  Loading,
  PageHeader,
  ProgressBar,
  ScoreBadge,
  Section,
  Sparkline,
  StaleNotice,
  StatusChip,
  fmtDate,
  fmtUsd,
} from "../components/ui";
import { EstimateView, YamlEditor } from "../components/suite";
import { RunGate, RunScore, listPollMs } from "./Runs";

export const CRON_PRESETS: { label: string; cron: string }[] = [
  { label: "Nightly at 02:00", cron: "0 2 * * *" },
  { label: "Weekdays at 06:00", cron: "0 6 * * 1-5" },
  { label: "Weekly, Monday 03:00", cron: "0 3 * * 1" },
  { label: "Every 6 hours", cron: "0 */6 * * *" },
];

export const ALERT_ON_LABEL: Record<AlertOn, string> = {
  gate_fail: "When the CI gate fails",
  regression: "When a scenario regresses",
  always: "After every run",
};

export function ScheduleForm({
  suiteId,
  suites,
  onCreated,
}: {
  suiteId?: number;
  suites?: { id: number; name: string }[];
  onCreated: () => void;
}) {
  const [sid, setSid] = useState<number | "">(suiteId ?? "");
  const [cron, setCron] = useState(CRON_PRESETS[0].cron);
  const [customCron, setCustomCron] = useState(false);
  const [webhook, setWebhook] = useState("");
  const [alertOn, setAlertOn] = useState<AlertOn>("gate_fail");
  const { busy, error, run } = useAction();
  const cronOk = cron.trim().split(/\s+/).length === 5;
  return (
    <form
      className="form-grid"
      onSubmit={async (e) => {
        e.preventDefault();
        if (sid === "") return;
        const r = await run(() =>
          apiSend("POST", "/schedules", { suite_id: sid, cron: cron.trim(), alert_webhook: webhook.trim() || null, alert_on: alertOn }),
        );
        if (r.ok) {
          setWebhook("");
          onCreated();
        }
      }}
    >
      {suiteId === undefined && (
        <div className="field">
          <label htmlFor="sch-suite">Suite</label>
          <select id="sch-suite" value={sid} onChange={(e) => setSid(e.target.value ? Number(e.target.value) : "")} required>
            <option value="">Choose a suite…</option>
            {(suites ?? []).map((s) => (
              <option key={s.id} value={s.id}>
                {s.name}
              </option>
            ))}
          </select>
        </div>
      )}
      <div className="field">
        <label htmlFor="sch-preset">Frequency</label>
        <select
          id="sch-preset"
          value={customCron || !CRON_PRESETS.some((p) => p.cron === cron) ? "custom" : cron}
          onChange={(e) => {
            if (e.target.value === "custom") {
              setCustomCron(true);
              document.getElementById("sch-cron")?.focus();
            } else {
              setCustomCron(false);
              setCron(e.target.value);
            }
          }}
        >
          {CRON_PRESETS.map((p) => (
            <option key={p.cron} value={p.cron}>
              {p.label}
            </option>
          ))}
          <option value="custom">Custom cron…</option>
        </select>
      </div>
      <div className="field">
        <label htmlFor="sch-cron">Cron expression (UTC)</label>
        <input id="sch-cron" value={cron} onChange={(e) => setCron(e.target.value)} aria-invalid={!cronOk} aria-describedby="sch-cron-hint" />
        <p id="sch-cron-hint" className="hint">
          Five fields: minute hour day-of-month month day-of-week. Scheduled runs catch breakage caused by agent updates, not
          just your own releases.
        </p>
      </div>
      <div className="field">
        <label htmlFor="sch-alert-on">Alert</label>
        <select id="sch-alert-on" value={alertOn} onChange={(e) => setAlertOn(e.target.value as AlertOn)}>
          {(Object.keys(ALERT_ON_LABEL) as AlertOn[]).map((k) => (
            <option key={k} value={k}>
              {ALERT_ON_LABEL[k]}
            </option>
          ))}
        </select>
      </div>
      <div className="field">
        <label htmlFor="sch-webhook">Alert webhook URL (optional)</label>
        <input
          id="sch-webhook"
          type="url"
          value={webhook}
          onChange={(e) => setWebhook(e.target.value)}
          placeholder="https://hooks.slack.com/services/…"
          aria-describedby="sch-webhook-hint"
        />
        <p id="sch-webhook-hint" className="hint">
          Slack-compatible JSON is posted with the Journey Score, gate result and a link to the report.
        </p>
      </div>
      {error && <Alert kind="error">{error}</Alert>}
      <div>
        <button type="submit" className="btn btn-primary" disabled={busy || !cronOk || sid === ""}>
          {busy ? "Saving…" : "Add schedule"}
        </button>
      </div>
    </form>
  );
}

function RunNow({ suite, agents, scenarioIds }: { suite: SuiteDetailT; agents: string[]; scenarioIds: string[] }) {
  const navigate = useNavigate();
  const [selAgents, setSelAgents] = useState<string[]>([]);
  const [selScenarios, setSelScenarios] = useState<string[]>([]);
  const [runs, setRuns] = useState<number | "">("");
  const [custom, setCustom] = useState(false);
  const { busy, error, run } = useAction();
  return (
    <div>
      {suite.estimate && <EstimateView estimate={suite.estimate} />}
      <details open={custom} onToggle={(e) => setCustom((e.target as HTMLDetailsElement).open)}>
        <summary>Run a subset (optional)</summary>
        <div className="form-grid">
          <fieldset>
            <legend>Agents (none selected = all in the suite)</legend>
            <div className="check-grid">
              {agents.map((a) => (
                <label key={a} className="inline-check">
                  <input
                    type="checkbox"
                    checked={selAgents.includes(a)}
                    onChange={(e) => setSelAgents(e.target.checked ? [...selAgents, a] : selAgents.filter((x) => x !== a))}
                  />
                  {a}
                </label>
              ))}
            </div>
          </fieldset>
          <fieldset>
            <legend>Scenarios (none selected = all)</legend>
            <div className="check-grid">
              {scenarioIds.map((s) => (
                <label key={s} className="inline-check">
                  <input
                    type="checkbox"
                    checked={selScenarios.includes(s)}
                    onChange={(e) => setSelScenarios(e.target.checked ? [...selScenarios, s] : selScenarios.filter((x) => x !== s))}
                  />
                  {s}
                </label>
              ))}
            </div>
          </fieldset>
          <div className="field narrow">
            <label htmlFor="run-override">Runs per scenario (blank = suite default)</label>
            <input
              id="run-override"
              type="number"
              min={1}
              max={20}
              value={runs}
              onChange={(e) => setRuns(e.target.value === "" ? "" : Math.max(1, Math.min(20, Number(e.target.value))))}
            />
          </div>
        </div>
      </details>
      {error && <Alert kind="error">{error}</Alert>}
      <button
        type="button"
        className="btn btn-primary"
        disabled={busy}
        onClick={async () => {
          const body: Record<string, unknown> = { suite_id: suite.id };
          if (selAgents.length) body.agents = selAgents;
          if (selScenarios.length) body.scenarios = selScenarios;
          if (runs !== "") body.runs = runs;
          const r = await run(() => apiSend<RunListItem>("POST", "/runs", body));
          if (r.ok) navigate(`/runs/${r.value.id}`);
        }}
      >
        {busy ? "Starting…" : "Run now"}
      </button>
    </div>
  );
}

export default function SuiteDetail() {
  const { id } = useParams();
  const navigate = useNavigate();
  const canRun = useCan("runner");
  const canEdit = useCan("editor");
  const suiteQ = useApi<SuiteDetailT>(`/suites/${id}`);
  const listQ = useApi<SuiteListItem[]>("/suites");
  const settling = useRef<number | null>(null);
  const runsQ = useApi<RunListItem[]>(`/runs?suite_id=${id}&limit=50`, (d) => listPollMs(d, settling));
  const schedQ = useApi<Schedule[]>("/schedules");
  const [editing, setEditing] = useState(false);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const del = useAction();
  useDocumentTitle(suiteQ.data?.name ?? "Suite");

  if (suiteQ.loading && !suiteQ.data) return <Loading />;
  if (suiteQ.error && !suiteQ.data) {
    // A deleted suite (links from old runs) or a malformed id: say so instead of the raw API error.
    if (/not found|valid integer|422|404/i.test(suiteQ.error))
      return (
        <Alert kind="info">
          This suite was deleted or doesn't exist. Its past runs are still listed under <Link to="/runs">Runs</Link>.
        </Alert>
      );
    return <ErrorBox error={suiteQ.error} onRetry={suiteQ.reload} />;
  }
  const suite = suiteQ.data;
  if (!suite) return null;

  const listItem = listQ.data?.find((s) => s.id === suite.id);
  const agents = suite.agents ?? listItem?.agents ?? [];
  const scenarios = suite.resolved?.scenarios ?? [];
  const schedules = (schedQ.data ?? []).filter((s) => s.suite_id === suite.id);
  const runs = runsQ.data ?? [];
  // Score trend: finished runs that could measure (cancelled partial runs and unmeasurable runs left out).
  const measured = runs.filter((r) => (r.status === "completed" || r.status === "budget_exceeded") && !r.gate_error);
  const trend = [...measured].reverse().map((r) => r.readiness ?? null);

  return (
    <>
      <PageHeader
        title={suite.name}
        subtitle={
          <>
            Target <code>{listItem?.target ?? `#${suite.target_id}`}</code>
            {(suite.packs ?? listItem?.packs ?? []).length > 0 && <> · packs: {(suite.packs ?? listItem?.packs ?? []).join(", ")}</>}
            {agents.length > 0 && <> · agents: {agents.join(", ")}</>}
          </>
        }
        actions={
          canEdit && (
            <>
              <button type="button" className="btn" aria-expanded={editing} onClick={() => setEditing(!editing)}>
                {editing ? "Close editor" : "Edit YAML"}
              </button>
              <button type="button" className="btn btn-danger-ghost" onClick={() => setConfirmDelete(true)}>
                Delete
              </button>
            </>
          )
        }
      />

      {(suite.resolved?.warnings ?? []).length > 0 && (
        <Alert kind="warn">
          <strong>Warnings</strong>
          <ul>
            {suite.resolved!.warnings.map((w, i) => (
              <li key={i}>{w}</li>
            ))}
          </ul>
        </Alert>
      )}

      {editing && canEdit && (
        <Section title="Edit suite YAML" id="edit-yaml">
          <YamlEditor
            initial={suite.yaml}
            saveLabel="Save changes"
            onSave={async (yaml) => {
              await apiSend("PUT", `/suites/${suite.id}`, { yaml });
              setEditing(false);
              suiteQ.reload();
            }}
          />
        </Section>
      )}
      {!editing && !canEdit && (
        <details className="card">
          <summary>View YAML</summary>
          <pre className="code-block">
            <code>{suite.yaml}</code>
          </pre>
        </details>
      )}

      <div className="grid grid-2">
        <Section title="Run now" id="run-now">
          {canRun ? (
            <RunNow suite={suite} agents={agents} scenarioIds={scenarios.map((s) => s.id)} />
          ) : (
            <p className="muted">You need the runner role to start runs.</p>
          )}
        </Section>
        <Section title="Agent Journey Score over time" id="trend">
          <div className="trend-big">
            <ScoreBadge value={measured[0]?.readiness ?? null} size="lg" />
            {measured[0]?.baseline_only && <BaselineBadge />}
            <Sparkline values={trend} width={260} height={60} label={`Journey Score trend for ${suite.name}`} />
          </div>
          <p className="muted small">
            {runs.length} run{runs.length === 1 ? "" : "s"} so far. The score is the latest finished run that could measure;
            cancelled runs and runs that could not measure are left out of the trend.
          </p>
        </Section>
      </div>

      <Section title={`Scenarios (${scenarios.length})`} id="scenarios">
        {scenarios.length === 0 ? (
          <Empty title="No runnable scenarios">
            <p>Check the suite's packs, include/exclude filters and facts.</p>
          </Empty>
        ) : (
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th scope="col">Scenario</th>
                  <th scope="col">Category</th>
                  <th scope="col">Login</th>
                  <th scope="col">Task</th>
                  <th scope="col">Why it matters</th>
                </tr>
              </thead>
              <tbody>
                {scenarios.map((s) => (
                  <tr key={s.id}>
                    <th scope="row">
                      {s.title ?? s.id}
                      <br />
                      <code className="small">{s.id}</code>
                    </th>
                    <td>
                      <Badge>{CATEGORY_LABEL[s.category ?? ""] ?? s.category ?? "—"}</Badge>
                    </td>
                    <td>{s.auth ?? "none"}</td>
                    <td>{s.task}</td>
                    <td className="muted">{s.why ?? "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>

      <Section title="Schedules" id="suite-schedules">
        {schedules.length === 0 ? (
          <p className="muted">Not scheduled. Nightly runs catch regressions caused by agent updates.</p>
        ) : (
          <ul className="plain-list">
            {schedules.map((s) => (
              <li key={s.id}>
                <code>{s.cron}</code> {s.enabled ? <Badge kind="good">enabled</Badge> : <Badge>paused</Badge>} · next{" "}
                {fmtDate(s.next_run_at)} · alert: {ALERT_ON_LABEL[s.alert_on] ?? s.alert_on}
                {s.alert_webhook ? " (webhook set)" : ""}
              </li>
            ))}
          </ul>
        )}
        {canEdit && (
          <details>
            <summary>Add a schedule</summary>
            <ScheduleForm suiteId={suite.id} onCreated={schedQ.reload} />
          </details>
        )}
      </Section>

      <StaleNotice error={runsQ.data && runsQ.error ? runsQ.error : null} />
      <Section title="Run history" id="history">
        {runsQ.loading && !runsQ.data ? (
          <Loading />
        ) : runs.length === 0 ? (
          <Empty title="No runs yet" />
        ) : (
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th scope="col">Run</th>
                  <th scope="col">Status</th>
                  <th scope="col">Journey Score</th>
                  <th scope="col">Gate</th>
                  <th scope="col">Cost</th>
                  <th scope="col">Trigger</th>
                  <th scope="col">Started</th>
                </tr>
              </thead>
              <tbody>
                {runs.map((r) => (
                  <tr key={r.id}>
                    <th scope="row">
                      <Link to={`/runs/${r.id}`}>#{r.id}</Link>
                    </th>
                    <td>
                      <StatusChip status={r.status} />
                      {r.baseline_only && (
                        <>
                          {" "}
                          <BaselineBadge />
                        </>
                      )}
                      {isActive(r.status) && <ProgressBar done={r.progress.done} total={r.progress.total} label={`Run ${r.id} progress`} />}
                    </td>
                    <td>
                      <RunScore run={r} />
                    </td>
                    <td>
                      <RunGate run={r} />
                    </td>
                    <td>{fmtUsd(r.cost_usd)}</td>
                    <td>
                      {r.trigger}
                      {r.created_by ? ` · ${r.created_by}` : ""}
                    </td>
                    <td>{fmtDate(r.created_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>

      <ConfirmDialog
        open={confirmDelete}
        title="Delete suite?"
        danger
        busy={del.busy}
        confirmLabel="Delete suite"
        message={
          <>
            <p>
              Delete <strong>{suite.name}</strong> and its schedules? Past run reports stay available.
            </p>
            {del.error && <Alert kind="error">{del.error}</Alert>}
          </>
        }
        onCancel={() => setConfirmDelete(false)}
        onConfirm={async () => {
          const r = await del.run(() => apiSend("DELETE", `/suites/${suite.id}`));
          if (r.ok) navigate("/suites");
        }}
      />
    </>
  );
}
