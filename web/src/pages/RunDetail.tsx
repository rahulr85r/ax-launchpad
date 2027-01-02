// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { useMemo, useRef, useState } from "react";
import { Link, useParams } from "react-router-dom";
import {
  downloadFile,
  isActive,
  isPending,
  openHtmlReport,
  pendingPollMs,
  type AgentScore,
  type CellStats,
  type JobListItem,
  type RunDetail as RunDetailT,
} from "../api";
import { useAction, useApi, useCan, useDocumentTitle } from "../hooks";
import {
  Alert,
  Badge,
  BaselineBadge,
  CATEGORY_LABEL,
  Empty,
  ErrorBox,
  FAILURE_CLASS,
  FIDELITY_LABEL,
  GatePill,
  HBar,
  Loading,
  PageHeader,
  ProgressBar,
  ScoreBadge,
  agentKindLabel,
  Section,
  StaleNotice,
  StatusChip,
  fmtDate,
  fmtDuration,
  fmtPct,
  fmtScore,
  fmtUsd,
} from "../components/ui";
import { IssueList } from "./Dashboard";
import { CancelRunButton } from "./Runs";

const CATEGORY_ORDER = ["task", "access", "perception", "accuracy", "safety", "handoff"];

function cellBg(rate: number | null | undefined): string {
  if (rate === null || rate === undefined) return "var(--cell-none)";
  const hue = Math.round(rate * 125);
  return `hsl(${hue} 70% 84%)`;
}

/** While a run is in progress there is no summary yet: derive a live matrix from job statuses. */
function liveMatrix(jobs: JobListItem[]): Record<string, Record<string, CellStats>> {
  const m: Record<string, Record<string, CellStats>> = {};
  for (const j of jobs) {
    const row = (m[j.scenario_id] ??= {});
    const c = (row[j.agent] ??= {
      runs: 0,
      passed: 0,
      failed: 0,
      errors: 0,
      pass_rate: null,
      outcomes: {},
      failure_classes: {},
      cost_usd: 0,
      needs_review: 0,
      job_ids: [],
    });
    c.job_ids.push(j.id);
    if (j.status === "skipped") {
      c.outcomes.skipped = (c.outcomes.skipped ?? 0) + 1;
      continue;
    }
    c.runs += 1;
    if (j.needs_review) c.needs_review += 1;
    if (j.status === "passed") c.passed += 1;
    if (j.status === "failed") c.failed += 1;
    if (j.status === "error") c.errors += 1;
    if (j.outcome) c.outcomes[j.outcome] = (c.outcomes[j.outcome] ?? 0) + 1;
    if (j.failure_class) c.failure_classes[j.failure_class] = (c.failure_classes[j.failure_class] ?? 0) + 1;
    c.cost_usd += j.cost_usd ?? 0;
    const judged = c.passed + c.failed;
    c.pass_rate = judged > 0 ? c.passed / judged : null;
  }
  return m;
}

function cellLabel(scenario: string, agent: string, c: CellStats | undefined): string {
  if (!c) return `${scenario} × ${agent}: not run`;
  const skipped = c.outcomes.skipped ?? 0;
  if (c.runs === 0 && skipped) return `${scenario} × ${agent}: skipped (${skipped}), not scored. Show why.`;
  const parts = [`${scenario} × ${agent}: pass rate ${fmtPct(c.pass_rate)}`, `${c.passed} of ${c.runs} runs passed`];
  if (c.outcomes.refused) parts.push(`${c.outcomes.refused} refused`);
  if (c.outcomes.blocked) parts.push(`${c.outcomes.blocked} blocked`);
  if (c.errors) parts.push(`${c.errors} errors`);
  if (skipped) parts.push(`${skipped} skipped`);
  if (c.needs_review) parts.push(`${c.needs_review} need review`);
  return parts.join(", ") + ". Show runs.";
}

function Matrix({
  scenarios,
  agents,
  matrix,
  selected,
  onSelect,
}: {
  scenarios: { id: string; title?: string | null; category?: string }[];
  agents: string[];
  matrix: Record<string, Record<string, CellStats>>;
  selected: { s: string; a: string } | null;
  onSelect: (s: string, a: string) => void;
}) {
  return (
    <div className="table-wrap">
      <table className="matrix">
        <caption className="sr-only">Pass rate for each scenario (rows) and agent (columns). Select a cell to see its runs.</caption>
        <thead>
          <tr>
            <th scope="col">Scenario</th>
            {agents.map((a) => (
              <th scope="col" key={a}>
                {a}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {scenarios.map((s) => (
            <tr key={s.id}>
              <th scope="row">
                <span className="matrix-title">{s.title ?? s.id}</span>
                {s.category && <span className="muted small block">{CATEGORY_LABEL[s.category] ?? s.category}</span>}
              </th>
              {agents.map((a) => {
                const c = matrix[s.id]?.[a];
                const isSel = selected?.s === s.id && selected?.a === a;
                const skipped = c?.outcomes.skipped ?? 0;
                const onlySkipped = !!c && c.runs === 0 && skipped > 0;
                const none = !c || c.pass_rate === null || c.pass_rate === undefined;
                return (
                  <td key={a}>
                    {c ? (
                      <button
                        type="button"
                        className={`cell ${none ? "cell-none" : ""} ${isSel ? "selected" : ""}`}
                        style={none ? undefined : { background: cellBg(c.pass_rate) }}
                        aria-pressed={isSel}
                        aria-label={cellLabel(s.title || s.id, a, c)}
                        onClick={() => onSelect(s.id, a)}
                      >
                        <span className="cell-rate">{onlySkipped ? "skipped" : fmtPct(c.pass_rate)}</span>
                        <span className="cell-meta" aria-hidden="true">
                          {onlySkipped ? "not scored" : `${c.passed}/${c.runs}`}
                          {c.outcomes.refused ? ` · ✋${c.outcomes.refused}` : ""}
                          {c.outcomes.blocked ? ` · ⛔${c.outcomes.blocked}` : ""}
                          {c.errors ? ` · ⚠${c.errors}` : ""}
                          {skipped && !onlySkipped ? ` · ${skipped} skipped` : ""}
                          {c.needs_review ? ` · ↺${c.needs_review}` : ""}
                        </span>
                      </button>
                    ) : (
                      <span className="cell cell-empty" aria-label={`${s.title || s.id} × ${a}: not run`}>
                        —
                      </span>
                    )}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
      <p className="legend muted small">
        Cell shows pass rate and passed/total runs. ✋ refused by the agent · ⛔ blocked by the site · ⚠ harness errors (excluded
        from the pass rate) · ↺ needs human review · <em>skipped</em>: not applicable to this agent, or a fact or login recipe
        is missing (select the cell for the reason). Skipped work is never scored.
      </p>
    </div>
  );
}

function AgentCard({ agent, score, baseline }: { agent: string; score: AgentScore; baseline?: boolean }) {
  const total = (score.refusals.wouldnt ?? 0) + (score.refusals.couldnt ?? 0) + (score.refusals.not_allowed ?? 0);
  return (
    <article className="card agent-card" aria-labelledby={`agent-${agent}`}>
      <div className="agent-card-head">
        <h3 id={`agent-${agent}`}>
          {agent} {baseline && <BaselineBadge />}
        </h3>
        <ScoreBadge value={score.readiness} />
      </div>
      <p className="muted small">
        Pass rate {fmtPct(score.pass_rate)} · cost {fmtUsd(score.cost_usd)}
      </p>
      <h4>By category</h4>
      {CATEGORY_ORDER.filter((c) => score.categories[c] !== undefined).map((c) => (
        <HBar key={c} label={CATEGORY_LABEL[c] ?? c} value={score.categories[c]} />
      ))}
      {Object.keys(score.categories).length === 0 && <p className="muted small">No category scores.</p>}
      <h4>Why runs failed</h4>
      {total === 0 ? (
        <p className="muted small">No failed runs.</p>
      ) : (
        <dl className="failure-classes">
          {(["wouldnt", "couldnt", "not_allowed"] as const).map((k) => (
            <div key={k}>
              <dt>
                {FAILURE_CLASS[k].label} <strong>{score.refusals[k] ?? 0}</strong>
              </dt>
              <dd className="muted small">{FAILURE_CLASS[k].explain}</dd>
            </div>
          ))}
        </dl>
      )}
    </article>
  );
}

export default function RunDetail() {
  const { id } = useParams();
  const canRun = useCan("runner");
  // A cancelled run stays pending until its running jobs stop and the summary is written; poll until then
  // (with a backoff, and a stop after 10 minutes in case a worker died).
  const settlingSince = useRef<number | null>(null);
  const [pollStopped, setPollStopped] = useState(false);
  const { data, error, loading, reload } = useApi<RunDetailT>(`/runs/${id}`, (d) => {
    if (!d) return null;
    const settling = isPending(d.run) && !isActive(d.run.status) && d.run.status !== "finalizing";
    if (!settling) settlingSince.current = null;
    else if (settlingSince.current === null) settlingSince.current = Date.now();
    const next = pendingPollMs(d.run, settlingSince.current);
    setPollStopped(next === null && isPending(d.run));
    return next;
  });
  const [selected, setSelected] = useState<{ s: string; a: string } | null>(null);
  const dl = useAction();
  useDocumentTitle(data ? `Run #${data.run.id}` : "Run");

  const matrix = useMemo(() => (data?.summary ? data.summary.matrix : liveMatrix(data?.jobs ?? [])), [data]);

  if (loading && !data) return <Loading />;
  if (error && !data) return <ErrorBox error={error} onRetry={reload} />;
  if (!data) return null;

  const { run, summary, jobs } = data;
  const pending = isPending(run);
  const runWarnings = summary ? summary.warnings : (data.warnings ?? []);
  const baselines = summary?.baselines ?? [];
  const onlyBaselines = !!summary && summary.agents.length > 0 && summary.agents.every((a) => baselines.includes(a));
  const agents = summary?.agents.length ? summary.agents : [...new Set(jobs.map((j) => j.agent))];
  const scenarios = summary?.scenarios.length
    ? summary.scenarios
    : [...new Set(jobs.map((j) => j.scenario_id))].map((sid) => ({ id: sid, title: data.titles?.[sid] }) as { id: string; title?: string | null; category?: string });
  const cellJobs = selected ? jobs.filter((j) => j.scenario_id === selected.s && j.agent === selected.a) : [];
  const score = summary ? (summary.journey_score !== undefined ? summary.journey_score : summary.readiness) : null;
  // Prefer the like-for-like comparison (same scenario × AI agent cells) when the summary has one.
  const cmp = summary?.comparison ?? null;
  const delta =
    cmp && cmp.previous !== null && cmp.current !== null
      ? cmp.current - cmp.previous
      : summary && score !== null && score !== undefined && summary.previous_readiness !== null && summary.previous_readiness !== undefined
        ? score - summary.previous_readiness
        : null;
  const prevRunId = cmp?.previous_run_id ?? summary?.previous_run_id;

  return (
    <>
      <PageHeader
        title={`Run #${run.id} — ${run.suite}`}
        subtitle={
          <>
            <StatusChip status={run.status} /> {(run.target ?? summary?.target) && <code>{run.target ?? summary?.target}</code>} ·
            triggered by {run.trigger}
            {run.created_by ? ` (${run.created_by})` : ""} · {fmtDate(run.created_at)}
          </>
        }
        actions={
          <>
            {canRun && isActive(run.status) && <CancelRunButton run={run} onDone={reload} />}
            <button type="button" className="btn" disabled={!summary || dl.busy} onClick={() => dl.run(() => openHtmlReport(run.id))}>
              Open HTML report
            </button>
            <div className="btn-group" role="group" aria-label="Download report">
              <button
                type="button"
                className="btn btn-small"
                disabled={!summary || dl.busy}
                onClick={() => dl.run(() => downloadFile(`/runs/${run.id}/report.json`, `run-${run.id}.json`))}
              >
                JSON
              </button>
              <button
                type="button"
                className="btn btn-small"
                disabled={!summary || dl.busy}
                onClick={() => dl.run(() => downloadFile(`/runs/${run.id}/junit.xml`, `run-${run.id}-junit.xml`))}
              >
                JUnit
              </button>
              <button
                type="button"
                className="btn btn-small"
                disabled={!summary || dl.busy}
                onClick={() => dl.run(() => downloadFile(`/runs/${run.id}/summary.md`, `run-${run.id}-summary.md`))}
              >
                Markdown
              </button>
            </div>
          </>
        }
      />
      {dl.error && <Alert kind="error">{dl.error}</Alert>}
      <StaleNotice error={data && error ? error : null} />

      {(isActive(run.status) || run.status === "finalizing") && (
        <Section title="In progress" id="progress">
          <ProgressBar done={run.progress.done} total={run.progress.total} label="Run progress" />
          <p className="muted small">
            {run.status === "finalizing"
              ? "All jobs have finished. Writing the summary and reports…"
              : "Each box below is one agent trying one journey, and fills in as it finishes. Select a box to see what the agent did, step by step, with screenshots. The full report appears when the run completes."}
          </p>
        </Section>
      )}
      {!summary && run.status === "cancelled" && pending && (
        <Alert kind="info">
          {pollStopped ? (
            <>
              <strong>Cancelled.</strong> Running jobs haven't reported back for 10 minutes (a worker may have stopped), so this
              page stopped checking.{" "}
              <button
                type="button"
                className="btn btn-small"
                onClick={() => {
                  settlingSince.current = Date.now();
                  setPollStopped(false);
                  reload();
                }}
              >
                Check again
              </button>
            </>
          ) : (
            <span role="status">
              <span className="spinner inline-spinner" aria-hidden="true" /> <strong>Cancelled.</strong> Waiting for running jobs
              to stop at their next step; the summary and reports appear here when they do.
            </span>
          )}
        </Alert>
      )}
      {run.status === "budget_exceeded" && (
        <Alert kind="warn">This run stopped early because the daily model budget was reached. Results below cover the jobs that finished.</Alert>
      )}

      {summary && (
        <div className="grid grid-3">
          <section className="card stat-card" aria-labelledby="run-readiness">
            <h2 id="run-readiness" className="stat-title">
              Agent Journey Score
            </h2>
            <div className="stat-row">
              <ScoreBadge value={score} size="lg" />
              {delta !== null && (
                <span
                  className={`delta ${delta >= 0 ? "up" : "down"}`}
                  title={cmp ? `Compared over the same ${cmp.cells} scenario × AI agent cells` : undefined}
                >
                  {delta >= 0 ? "▲" : "▼"} {Math.abs(delta).toFixed(1)}
                  <span className="sr-only"> points</span> vs <Link to={`/runs/${prevRunId}`}>run #{prevRunId}</Link>
                </span>
              )}
            </div>
            <p className="muted small">{onlyBaselines ? agentKindLabel({ fidelity: summary.fidelity, baseline: true }) : FIDELITY_LABEL[summary.fidelity] ?? summary.fidelity}</p>
            {summary.authorization && (
              <p className="muted small">
                {summary.read_only && <Badge kind="neutral">read-only</Badge>} Authorised by: {summary.authorization}
              </p>
            )}
            {summary.baseline_only || onlyBaselines ? (
              <p className="small">
                <Badge kind="warn">baseline only</Badge> No AI agent ran, so there is no Agent Journey Score. A scripted baseline
                shows the journeys are passable, not how AI agents do; its own result is under Per agent.
              </p>
            ) : baselines.length > 0 ? (
              <p className="muted small">AI agents only; baselines ({baselines.join(", ")}) are shown but not scored.</p>
            ) : null}
            {(summary.unavailable_agents ?? []).length > 0 && (
              <p className="small">
                <Badge kind="warn">not run</Badge> Unavailable: {(summary.unavailable_agents ?? []).join(", ")}.
              </p>
            )}
            {summary.counts && (
              <p className="muted small">
                Jobs:{" "}
                {["passed", "failed", "error", "skipped", "cancelled"]
                  .filter((k) => summary.counts?.[k])
                  .map((k) => `${summary.counts?.[k]} ${k}`)
                  .join(" · ")}
              </p>
            )}
          </section>
          <section className="card stat-card" aria-labelledby="run-gate">
            <h2 id="run-gate" className="stat-title">
              CI gate
            </h2>
            {summary.gate ? (
              <>
                <GatePill passed={summary.gate.passed} error={summary.gate.error} configured={run.gate_configured} />
                {summary.gate.reasons.length > 0 && (
                  <ul className="small">
                    {summary.gate.reasons.map((r, i) => (
                      <li key={i}>{r}</li>
                    ))}
                  </ul>
                )}
                {(summary.gate.notes ?? []).length > 0 && (
                  <ul className="small muted">
                    {(summary.gate.notes ?? []).map((r, i) => (
                      <li key={i}>{r}</li>
                    ))}
                  </ul>
                )}
                {run.gate_configured === false && (
                  <p className="muted small">
                    No score threshold is set, so the gate only checks that the run could measure. Add <code>gate.fail_under</code>{" "}
                    to the suite to fail CI on low scores.
                  </p>
                )}
              </>
            ) : (
              <p className="muted">No gate result for this run.</p>
            )}
          </section>
          <section className="card stat-card" aria-labelledby="run-facts">
            <h2 id="run-facts" className="stat-title">
              Run facts
            </h2>
            <dl className="kv">
              <dt>Duration</dt>
              <dd>{fmtDuration(summary.duration_s)}</dd>
              <dt>Model cost</dt>
              <dd>{fmtUsd(summary.cost_usd)}</dd>
              <dt>Agents</dt>
              <dd>{summary.agents.length}</dd>
              <dt>Scenarios</dt>
              <dd>{summary.scenarios.length}</dd>
              <dt>Judge</dt>
              <dd>
                {summary.judge_models.length
                  ? summary.judge_models.map((m, i) => (
                      <span key={m}>
                        {i > 0 && ", "}
                        <ModelRef value={m} />
                      </span>
                    ))
                  : "—"}
              </dd>
            </dl>
          </section>
        </div>
      )}

      {runWarnings.length > 0 && (
        <Alert kind="warn">
          <strong>Warnings</strong>
          <ul>
            {runWarnings.map((w, i) => (
              <li key={i}>{w}</li>
            ))}
          </ul>
        </Alert>
      )}

      {summary && summary.regressions.length > 0 && (
        <Section title={`Regressions vs run #${summary.previous_run_id}`} id="regressions">
          <table className="table">
            <thead>
              <tr>
                <th scope="col">Scenario</th>
                <th scope="col">Agent</th>
                <th scope="col">Before</th>
                <th scope="col">Now</th>
              </tr>
            </thead>
            <tbody>
              {summary.regressions.map((r) => (
                <tr key={`${r.scenario_id}-${r.agent}`}>
                  <th scope="row">{r.scenario_id}</th>
                  <td>{r.agent}</td>
                  <td>{fmtPct(r.previous)}</td>
                  <td>
                    <strong className="text-bad">{fmtPct(r.current)}</strong>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </Section>
      )}

      <Section title="Scenario × agent results" id="matrix">
        {jobs.length === 0 ? (
          <Empty title="No jobs yet" />
        ) : (
          <Matrix
            scenarios={scenarios}
            agents={agents}
            matrix={matrix}
            selected={selected}
            onSelect={(s, a) => setSelected(selected?.s === s && selected?.a === a ? null : { s, a })}
          />
        )}
        {selected && (
          <div className="cell-detail" aria-live="polite">
            <h3>
              {selected.s} × {selected.a}
            </h3>
            <table className="table">
              <thead>
                <tr>
                  <th scope="col">Run</th>
                  <th scope="col">Status</th>
                  <th scope="col">Outcome</th>
                  <th scope="col">Why it failed</th>
                  <th scope="col">Error or reason</th>
                  <th scope="col">Steps</th>
                  <th scope="col">Time</th>
                  <th scope="col">Cost</th>
                </tr>
              </thead>
              <tbody>
                {cellJobs.map((j) => (
                  <tr key={j.id}>
                    <th scope="row">
                      <Link to={`/jobs/${j.id}`}>Repetition {j.repetition}</Link>
                      {j.needs_review && (
                        <>
                          {" "}
                          <Badge kind="warn">needs review</Badge>
                        </>
                      )}
                    </th>
                    <td>
                      <StatusChip status={j.status} />
                    </td>
                    <td>{j.outcome ?? "—"}</td>
                    <td>{j.failure_class ? FAILURE_CLASS[j.failure_class]?.label ?? j.failure_class : "—"}</td>
                    <td className="small break">{j.error ?? "—"}</td>
                    <td>{j.steps ?? "—"}</td>
                    <td>{fmtDuration(j.duration_s)}</td>
                    <td>{fmtUsd(j.cost_usd)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>

      {summary && Object.keys(summary.agent_scores).length > 0 && (
        <section aria-labelledby="per-agent">
          <h2 id="per-agent" className="section-title">
            Per agent
          </h2>
          <div className="grid grid-3">
            {Object.entries(summary.agent_scores)
              // AI agents first, ranked by score; baselines (not AI) after them, never ranked among them.
              .sort((a, b) => Number(baselines.includes(a[0])) - Number(baselines.includes(b[0])) || (b[1].readiness ?? -1) - (a[1].readiness ?? -1))
              .map(([a, s]) => (
                <AgentCard key={a} agent={a} score={s} baseline={baselines.includes(a)} />
              ))}
          </div>
        </section>
      )}

      {summary && (
        <Section title="Top issues to fix" id="issues">
          {summary.top_issues.length === 0 ? (
            <Empty title="No site issues detected in this run" />
          ) : (
            <IssueList issues={summary.top_issues} />
          )}
        </Section>
      )}

      {!summary && !pending && (
        <Alert kind={run.status === "failed" ? "error" : "info"}>
          {run.status === "failed"
            ? "This run failed before its results could be scored."
            : "No summary is available for this run."}{" "}
          Select a cell in the matrix to open individual jobs. Journey Score: {fmtScore(run.readiness)}.
        </Alert>
      )}
    </>
  );
}

/** A model reference such as anthropic:claude-opus-5-5. It may wrap after the provider, never inside the model name. */
function ModelRef({ value }: { value: string }) {
  const at = value.indexOf(":");
  if (at < 0) return <span className="model-name">{value}</span>;
  return (
    <>
      {value.slice(0, at + 1)}
      <wbr />
      <span className="model-name">{value.slice(at + 1)}</span>
    </>
  );
}
