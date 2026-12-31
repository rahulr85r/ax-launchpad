// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { useRef } from "react";
import { Link } from "react-router-dom";
import { AUTHORISED_STATUSES, type AgentInfo, type Dashboard as DashboardData, type DashboardExcluded, type Target, isActive } from "../api";
import { useApi, useCan, useDocumentTitle } from "../hooks";
import { RunGate, RunScore, SuiteName, listPollMs } from "./Runs";
import {
  Alert,
  BaselineBadge,
  Empty,
  ErrorBox,
  Loading,
  Meter,
  PageHeader,
  ProgressBar,
  ScoreBadge,
  Section,
  SeverityBadge,
  Sparkline,
  StaleNotice,
  StatusChip,
  fmtDate,
  fmtPct,
  fmtUsd,
} from "../components/ui";

/** No AI agent can run yet: say how to fix that (admins do it in the browser). */
function ConnectModel() {
  const isAdmin = useCan("admin");
  const agents = useApi<AgentInfo[]>("/agents");
  if (!agents.data || agents.data.some((a) => a.available && !a.baseline)) return null;
  return (
    <Alert kind="info">
      <strong>No AI model is connected yet,</strong> so only the scripted demo reference can run.{" "}
      {isAdmin ? (
        <>
          Paste a Claude, OpenAI or Gemini key in{" "}
          <Link to="/setup" className="btn btn-primary btn-small">
            Server setup
          </Link>
        </>
      ) : (
        "Ask an admin to connect one in Server setup."
      )}
    </Alert>
  );
}

function GetStarted({ counts, hasVerified, hasRuns }: { counts: DashboardData["counts"]; hasVerified: boolean; hasRuns: boolean }) {
  const canEdit = useCan("editor");
  const steps = [
    {
      done: counts.targets > 0,
      title: "Add a target",
      body: "The site you want to test — use a staging origin, or the bundled demo bank (http://127.0.0.1:8701) to try it out.",
      link: "/targets",
      cta: "Add target",
    },
    {
      done: hasVerified,
      title: "Verify you own it",
      body:
        "Add a DNS TXT record or a /.well-known/ax-launchpad.json file. localhost and private-network hosts can't be verified that way: an admin adds them to the allowlist in Settings (axl serve --with-demo does this for the demo sites).",
      link: "/targets",
      cta: "Verify",
    },
    {
      done: counts.suites > 0,
      title: "Create a suite from an industry pack",
      body: "Pick banking, retail or insurance, fill in a few facts about your site, and choose which agents to test.",
      link: "/suites/new",
      cta: "New suite",
    },
    {
      done: hasRuns,
      title: "Run it and read the report",
      body: "See which agents can complete your key journeys, where they get stuck, and what to fix first.",
      link: "/suites",
      cta: "Run a suite",
    },
  ];
  return (
    <Section title="Get started" id="get-started">
      <div className="guide-cta">
        <div>
          <p className="check-title">New here? Use the guided setup.</p>
          <p className="muted">
            It walks you through each step with plain instructions: try a demo, test your public pages read-only, or run full
            journeys on staging. No command line needed.
          </p>
        </div>
        <Link to="/guide" className="btn btn-primary btn-lg">
          Start the guided setup
        </Link>
      </div>
      <p className="subhead">Or do it yourself, in four steps:</p>
      <ol className="checklist">
        {steps.map((s, i) => (
          <li key={s.title} className={s.done ? "done" : ""}>
            <span className="check-mark" aria-hidden="true">
              {s.done ? "✓" : i + 1}
            </span>
            <div>
              <p className="check-title">
                {s.title} {s.done && <span className="sr-only">(done)</span>}
              </p>
              <p className="muted">{s.body}</p>
            </div>
            {!s.done && canEdit && (
              <Link to={s.link} className="btn btn-small">
                {s.cta}
              </Link>
            )}
          </li>
        ))}
      </ol>
      <p className="hint">
        Prefer the terminal? <code>axl quickstart</code> starts the demo sites and runs the banking pack in one command.
      </p>
    </Section>
  );
}

const EXCLUDED_REASON: Record<DashboardExcluded["reason"], string> = {
  could_not_measure: "could not measure",
  baseline_only: "was baseline only (not AI)",
  no_score: "produced no score",
};

/** Explains what the headline averages, and which suites' latest runs were left out. */
function HeadlineHint({ data }: { data: DashboardData }) {
  const basis = data.readiness_basis ?? [];
  const excluded = data.readiness_excluded ?? [];
  const onlyBaselines = basis.length === 0 && excluded.length > 0 && excluded.every((e) => e.reason === "baseline_only");
  return (
    <div className="muted small headline-hint">
      {basis.length > 0 ? (
        <p>
          Mean of each suite's latest finished run that could measure, AI agents only ({basis.length} suite
          {basis.length === 1 ? "" : "s"}:{" "}
          {basis.map((b, i) => (
            <span key={`${b.suite}-${b.target}`}>
              {i > 0 && ", "}
              <Link to={`/runs/${b.run_id}`}>
                {b.suite} {b.readiness.toFixed(0)}
              </Link>
            </span>
          ))}
          ). Cancelled runs, runs that could not measure and baseline-only runs are not counted.
        </p>
      ) : onlyBaselines ? (
        <p>
          No AI agent has been scored yet. The runs so far used only the scripted baseline (not AI), which shows the journeys
          are passable but is never part of the Journey Score.
        </p>
      ) : (
        <p>Mean of each suite's latest finished run that could measure, AI agents only. No run qualifies yet.</p>
      )}
      {excluded.length > 0 && basis.length > 0 && (
        <p>
          Not counted:{" "}
          {excluded.map((e, i) => (
            <span key={`${e.suite}-${e.target}`}>
              {i > 0 && "; "}
              {e.suite}: latest run <Link to={`/runs/${e.run_id}`}>#{e.run_id}</Link> {EXCLUDED_REASON[e.reason]}
              {basis.some((b) => b.suite === e.suite && b.target === e.target) ? ", so its last measured score is used" : ""}
            </span>
          ))}
          .
        </p>
      )}
    </div>
  );
}

export default function Dashboard() {
  useDocumentTitle("Dashboard");
  const settling = useRef<number | null>(null);
  const { data, error, loading, reload } = useApi<DashboardData>("/dashboard", (d) => {
    const next = listPollMs(d?.latest_runs ?? null, settling);
    return next === null ? null : Math.max(next, 5000);
  });
  const needsTargets = data !== null && data.counts.suites === 0;
  const targets = useApi<Target[]>(needsTargets ? "/targets" : null);

  if (loading && !data) return <Loading />;
  if (error && !data) return <ErrorBox error={error} onRetry={reload} />;
  if (!data) return null;

  const hasVerified = (targets.data ?? []).some((t) => AUTHORISED_STATUSES.includes(t.verification.status));
  const trend = data.readiness_trend.map((p) => p.readiness);
  const aiAgents = data.agents.filter((a) => !a.baseline);
  const baselineAgents = data.agents.filter((a) => a.baseline);
  const budgetPct = data.budget.daily_cap_usd > 0 ? data.budget.spent_today_usd / data.budget.daily_cap_usd : 0;

  return (
    <>
      <PageHeader
        title="Dashboard"
        subtitle="How ready your sites are for the AI agents your customers use."
        actions={
          <Link to="/suites" className="btn btn-primary">
            Run a suite
          </Link>
        }
      />
      <StaleNotice error={data && error ? error : null} />
      {data.kill_switch && <Alert kind="error">The kill switch is on — no tests will run until an admin turns it off.</Alert>}
      <ConnectModel />
      {budgetPct >= 0.9 && (
        <Alert kind="warn">
          {fmtUsd(data.budget.spent_today_usd)} of today's {fmtUsd(data.budget.daily_cap_usd)} model budget is spent. New runs
          may stop early with “budget exceeded”.
        </Alert>
      )}

      {data.counts.suites === 0 && (
        <GetStarted counts={data.counts} hasVerified={hasVerified} hasRuns={data.latest_runs.length > 0} />
      )}

      <div className="grid grid-3">
        <section className="card stat-card" aria-labelledby="readiness-h">
          <h2 id="readiness-h" className="stat-title">
            Agent Journey Score
          </h2>
          <div className="stat-row">
            <ScoreBadge value={data.readiness} size="lg" />
            <span className="trend">
              <Sparkline values={trend} label="Journey Score after each counted run" />
            </span>
          </div>
          <HeadlineHint data={data} />
          <p className="muted small">Weighted across task completion, access, perception, accuracy, safety and login handoff.</p>
        </section>

        <section className="card stat-card" aria-labelledby="budget-h">
          <h2 id="budget-h" className="stat-title">
            Model spend today
          </h2>
          <p className="stat-big">
            {fmtUsd(data.budget.spent_today_usd)} <span className="muted">of {fmtUsd(data.budget.daily_cap_usd)}</span>
          </p>
          <Meter value={data.budget.spent_today_usd} max={data.budget.daily_cap_usd} label="Daily model budget used" />
          <p className="muted small">{fmtUsd(data.budget.remaining_usd)} remaining. The cap is enforced on every model call.</p>
        </section>

        <section className="card stat-card" aria-labelledby="counts-h">
          <h2 id="counts-h" className="stat-title">
            At a glance
          </h2>
          <dl className="counts">
            <div>
              <dt>Targets</dt>
              <dd>
                <Link to="/targets">{data.counts.targets}</Link>
              </dd>
            </div>
            <div>
              <dt>Suites</dt>
              <dd>
                <Link to="/suites">{data.counts.suites}</Link>
              </dd>
            </div>
            <div>
              <dt>Schedules</dt>
              <dd>
                <Link to="/schedules">{data.counts.schedules}</Link>
              </dd>
            </div>
            <div>
              <dt>Runs today</dt>
              <dd>
                <Link to="/runs">{data.counts.runs_today}</Link>
              </dd>
            </div>
          </dl>
        </section>
      </div>

      <div className="grid grid-2">
        <Section title="Agent leaderboard" id="leaderboard">
          {data.agents.length === 0 ? (
            <Empty title="No agent results yet">
              <p>Run a suite to see how each agent performs on your site.</p>
            </Empty>
          ) : (
            <>
              {aiAgents.length === 0 ? (
                <p className="muted">No AI agent results yet. Add an API key or a local model, then run a suite with AI agents.</p>
              ) : (
                <table className="table">
                  <caption className="sr-only">AI agents ranked by Journey Score: each agent's latest measured result per suite, averaged</caption>
                  <thead>
                    <tr>
                      <th scope="col">Rank</th>
                      <th scope="col">AI agent</th>
                      <th scope="col">Journey Score</th>
                      <th scope="col">Pass rate</th>
                      <th scope="col">Suites</th>
                    </tr>
                  </thead>
                  <tbody>
                    {[...aiAgents]
                      .sort((a, b) => (b.readiness ?? -1) - (a.readiness ?? -1))
                      .map((a, i) => (
                        <tr key={a.agent}>
                          <td>{i + 1}</td>
                          <th scope="row">{a.agent}</th>
                          <td>
                            <ScoreBadge value={a.readiness} size="sm" />
                          </td>
                          <td>{fmtPct(a.pass_rate)}</td>
                          <td>{a.suites ?? a.runs}</td>
                        </tr>
                      ))}
                  </tbody>
                </table>
              )}
              {baselineAgents.length > 0 && (
                <>
                  <h3 className="subhead">Baselines (not ranked)</h3>
                  <table className="table">
                    <caption className="sr-only">Scripted baselines, not AI agents and not ranked</caption>
                    <thead>
                      <tr>
                        <th scope="col">Baseline</th>
                        <th scope="col">Score</th>
                        <th scope="col">Pass rate</th>
                        <th scope="col">Suites</th>
                      </tr>
                    </thead>
                    <tbody>
                      {baselineAgents.map((a) => (
                        <tr key={a.agent}>
                          <th scope="row">
                            {a.agent} <BaselineBadge />
                          </th>
                          <td>
                            <ScoreBadge value={a.readiness} size="sm" />
                          </td>
                          <td>{fmtPct(a.pass_rate)}</td>
                          <td>{a.suites ?? a.runs}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  <p className="muted small">
                    Scripted reference journeys show a journey is passable. They are not AI and never count towards the Journey Score.
                  </p>
                </>
              )}
              <p className="muted small">Each agent's latest measured result per suite, averaged. Cancelled runs and runs that could not measure are left out.</p>
            </>
          )}
        </Section>

        <Section
          title="Latest runs"
          id="latest-runs"
          actions={
            <Link to="/runs" className="btn btn-small">
              All runs
            </Link>
          }
        >
          {data.latest_runs.length === 0 ? (
            <Empty title="No runs yet" />
          ) : (
            <ul className="run-list">
              {data.latest_runs.slice(0, 8).map((r) => (
                <li key={r.id}>
                  <div className="run-list-main">
                    <Link to={`/runs/${r.id}`}>#{r.id}</Link> <SuiteName run={r} />
                    <StatusChip status={r.status} />
                    <RunGate run={r} empty={null} />
                    {r.baseline_only && <BaselineBadge />}
                  </div>
                  <div className="run-list-meta">
                    {isActive(r.status) ? (
                      <ProgressBar done={r.progress.done} total={r.progress.total} label={`Run ${r.id} progress`} />
                    ) : (
                      <span className="muted">
                        Journey Score <RunScore run={r} /> · {fmtUsd(r.cost_usd)} · {fmtDate(r.created_at)}
                      </span>
                    )}
                  </div>
                </li>
              ))}
            </ul>
          )}
        </Section>
      </div>

      <Section title="Top issues to fix" id="top-issues">
        {data.top_issues.length === 0 ? (
          <Empty title="No issues found yet">
            <p>Issues appear here after a run — things like unlabeled buttons, text inside images and pop-ups that block agents.</p>
          </Empty>
        ) : (
          <IssueList issues={data.top_issues.slice(0, 6)} />
        )}
      </Section>
    </>
  );
}

export function IssueList({ issues }: { issues: DashboardData["top_issues"] }) {
  return (
    <ul className="issue-list">
      {issues.map((iss, i) => (
        <li key={`${iss.title}-${i}`} className={`issue sev-${iss.severity}`}>
          <div className="issue-head">
            <h3>{iss.title}</h3>
            <SeverityBadge severity={iss.severity} />
            {iss.wcag && <span className="chip chip-neutral">WCAG {iss.wcag}</span>}
            {iss.runs != null && (
              <span className="muted small">
                {iss.runs} run{iss.runs === 1 ? "" : "s"} affected
              </span>
            )}
          </div>
          <p>{iss.detail}</p>
          {iss.fix && (
            <p className="fix">
              <strong>Suggested fix:</strong> {iss.fix}
            </p>
          )}
          {(iss.scenarios.length > 0 || iss.agents.length > 0) && (
            <p className="muted small">
              {iss.scenarios.length > 0 && <>Scenarios: {iss.scenarios.join(", ")}. </>}
              {iss.agents.length > 0 && <>Agents affected: {iss.agents.join(", ")}.</>}
            </p>
          )}
          {iss.urls.length > 0 && (
            <details>
              <summary>Pages ({iss.urls.length})</summary>
              <ul className="url-list">
                {iss.urls.slice(0, 20).map((u) => (
                  <li key={u}>
                    <code>{u}</code>
                  </li>
                ))}
              </ul>
            </details>
          )}
        </li>
      ))}
    </ul>
  );
}
