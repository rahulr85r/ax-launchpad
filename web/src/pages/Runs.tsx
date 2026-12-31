// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { useRef, useState, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { apiSend, isActive, isPending, type RunListItem, type RunStatus } from "../api";
import { useAction, useApi, useCan, useDocumentTitle } from "../hooks";
import {
  Alert,
  BaselineBadge,
  ConfirmDialog,
  Empty,
  ErrorBox,
  GatePill,
  Loading,
  PageHeader,
  ProgressBar,
  Section,
  StaleNotice,
  StatusChip,
  fmtDate,
  fmtScore,
  fmtUsd,
} from "../components/ui";

const FILTERS: { value: "all" | RunStatus; label: string }[] = [
  { value: "all", label: "All" },
  { value: "running", label: "Running" },
  { value: "queued", label: "Queued" },
  { value: "finalizing", label: "Finalizing" },
  { value: "completed", label: "Completed" },
  { value: "failed", label: "Failed" },
  { value: "cancelled", label: "Cancelled" },
  { value: "budget_exceeded", label: "Budget exceeded" },
];

/** Gate cell for run lists: the same three states as Run detail, once the run has a gate result. */
export function RunGate({ run, empty = "—" }: { run: RunListItem; empty?: ReactNode }) {
  if (isPending(run) || run.gate_passed === null || run.gate_passed === undefined) return <>{empty}</>;
  return <GatePill passed={run.gate_passed} error={run.gate_error} configured={run.gate_configured} />;
}

/** A run's score; a cancelled run's score covers only the jobs that finished, so it is marked partial. */
export function RunScore({ run }: { run: RunListItem }) {
  if (run.status === "cancelled" && run.readiness !== null && run.readiness !== undefined)
    return (
      <span title="Cancelled: the score covers only the jobs that finished and is never used as the suite's score">
        {fmtScore(run.readiness)} <span className="muted small">partial</span>
      </span>
    );
  return <>{fmtScore(run.readiness)}</>;
}

/** Suite name, linked while the suite exists; runs of a deleted suite keep their name but lose the link. */
export function SuiteName({ run }: { run: RunListItem }) {
  if (run.suite_id === null || run.suite_id === undefined)
    return (
      <span title="This suite was deleted. Its runs and reports are kept.">
        {run.suite} <span className="muted small">(deleted)</span>
      </span>
    );
  return <Link to={`/suites/${run.suite_id}`}>{run.suite}</Link>;
}

/** Keep polling a list while any run is active, finalizing, or cancelled with running jobs still stopping. */
export function listPollMs(runs: RunListItem[] | null, since: { current: number | null }): number | null {
  const pending = (runs ?? []).filter(isPending);
  if (pending.length === 0) {
    since.current = null;
    return null;
  }
  if (pending.some((r) => isActive(r.status) || r.status === "finalizing")) {
    since.current = null;
    return 3000;
  }
  since.current ??= Date.now();
  const waited = Date.now() - since.current;
  return waited < 60_000 ? 3000 : waited < 10 * 60_000 ? 10_000 : null;
}

export function CancelRunButton({ run, onDone }: { run: RunListItem; onDone: () => void }) {
  const [open, setOpen] = useState(false);
  const { busy, error, run: act } = useAction();
  return (
    <>
      <button type="button" className="btn btn-small btn-danger-ghost" onClick={() => setOpen(true)}>
        Cancel
      </button>
      <ConfirmDialog
        open={open}
        title={`Cancel run #${run.id}?`}
        danger
        busy={busy}
        confirmLabel="Cancel run"
        message={
          <>
            <p>Queued jobs won't start and running jobs stop at their next step. Results so far are kept.</p>
            {error && <Alert kind="error">{error}</Alert>}
          </>
        }
        onCancel={() => setOpen(false)}
        onConfirm={async () => {
          const r = await act(() => apiSend("POST", `/runs/${run.id}/cancel`));
          if (r.ok) {
            setOpen(false);
            onDone();
          }
        }}
      />
    </>
  );
}

export default function Runs() {
  useDocumentTitle("Runs");
  const canRun = useCan("runner");
  const [filter, setFilter] = useState<"all" | RunStatus>("all");
  const settling = useRef<number | null>(null);
  const { data, error, loading, reload } = useApi<RunListItem[]>("/runs?limit=100", (d) => listPollMs(d, settling));
  const rows = (data ?? []).filter((r) => filter === "all" || r.status === filter);
  const active = (data ?? []).filter((r) => isActive(r.status)).length;

  return (
    <>
      <PageHeader
        title="Runs"
        subtitle={active > 0 ? `${active} run${active === 1 ? "" : "s"} in progress — this page refreshes automatically.` : "Every suite run, newest first."}
      />
      <StaleNotice error={data && error ? error : null} />
      <Section
        title="Run history"
        id="runs"
        actions={
          <div className="field inline">
            <label htmlFor="run-filter">Status</label>
            <select id="run-filter" value={filter} onChange={(e) => setFilter(e.target.value as "all" | RunStatus)}>
              {FILTERS.map((f) => (
                <option key={f.value} value={f.value}>
                  {f.label}
                </option>
              ))}
            </select>
          </div>
        }
      >
        {loading && !data ? (
          <Loading />
        ) : error && !data ? (
          <ErrorBox error={error} onRetry={reload} />
        ) : rows.length === 0 ? (
          <Empty title={filter === "all" ? "No runs yet" : "No runs with this status"}>
            {filter === "all" && (
              <p>
                Start one from a <Link to="/suites">suite</Link>, from CI with <code>axl run suite.yaml</code>, or on a schedule.
              </p>
            )}
          </Empty>
        ) : (
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th scope="col">Run</th>
                  <th scope="col">Suite</th>
                  <th scope="col">Status</th>
                  <th scope="col">Journey Score</th>
                  <th scope="col">Gate</th>
                  <th scope="col">Cost</th>
                  <th scope="col">Triggered</th>
                  <th scope="col">Started</th>
                  {canRun && (
                    <th scope="col">
                      <span className="sr-only">Actions</span>
                    </th>
                  )}
                </tr>
              </thead>
              <tbody>
                {rows.map((r) => (
                  <tr key={r.id}>
                    <th scope="row">
                      <Link to={`/runs/${r.id}`}>#{r.id}</Link>
                    </th>
                    <td>
                      <SuiteName run={r} />
                    </td>
                    <td className="status-cell">
                      <StatusChip status={r.status} />
                      {isActive(r.status) && <ProgressBar done={r.progress.done} total={r.progress.total} label={`Run ${r.id} progress`} />}
                      {r.baseline_only && (
                        <>
                          {" "}
                          <BaselineBadge />
                        </>
                      )}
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
                      {r.created_by ? <span className="muted"> · {r.created_by}</span> : null}
                    </td>
                    <td>{fmtDate(r.created_at)}</td>
                    {canRun && <td>{isActive(r.status) && <CancelRunButton run={r} onDone={reload} />}</td>}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>
    </>
  );
}
