// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { useState, type ReactNode } from "react";
import { Link, useParams } from "react-router-dom";
import { apiGet, downloadSignedLink, evidencePath, type JobResult, type NetworkEntry, type RecordingLink, type StepEvent } from "../api";
import { useAction, useApi, useCan, useDocumentTitle } from "../hooks";
import {
  Alert,
  Badge,
  Empty,
  ErrorBox,
  EvidenceImage,
  FAILURE_CLASS,
  FIDELITY_LABEL,
  Loading,
  Modal,
  PageHeader,
  Section,
  SeverityBadge,
  StaleNotice,
  StatusChip,
  fmtDuration,
  fmtUsd,
} from "../components/ui";
import { AnswerText } from "../components/answer";

const EVENT_LABEL: Record<StepEvent["kind"], string> = {
  action: "Action",
  agent_message: "Agent said",
  ask_user: "Agent asked the user",
  responder: "Simulated user replied",
  navigation: "Navigated",
  blocked: "Blocked by scope",
  error: "Error",
  note: "Note",
  refusal: "Refusal",
};

const VERDICT_KIND: Record<string, string> = { pass: "good", fail: "bad", unclear: "warn", unjudged: "neutral" };

function CheckIcon({ passed }: { passed: boolean | null }) {
  if (passed === null) return <Badge>n/a</Badge>;
  return passed ? <Badge kind="good">pass</Badge> : <Badge kind="bad">fail</Badge>;
}

function describeDetail(d: Record<string, unknown> | undefined): string {
  if (!d) return "";
  const entries = Object.entries(d).filter(([, v]) => v !== null && v !== undefined && v !== "");
  if (entries.length === 0) return "";
  return entries
    .map(([k, v]) => `${k}=${typeof v === "string" ? v : JSON.stringify(v)}`)
    .join(" ")
    .slice(0, 300);
}

function fmtBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${Math.round(n / 1024)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

const RECORDING_HOW: Record<RecordingLink["kind"], ReactNode> = {
  video: <>Plays in Chrome, Edge or Firefox (drag it onto a browser tab), or in VLC.</>,
  trace: (
    <>
      Run <code>npx playwright show-trace trace.zip</code>, or drop it on{" "}
      <a href="https://trace.playwright.dev" target="_blank" rel="noopener noreferrer">
        trace.playwright.dev
      </a>{" "}
      (the viewer opens the file locally in your browser; it is not uploaded).
    </>
  ),
  har: <>Browser devtools → Network tab → Import HAR file (the upload arrow), or any HAR viewer.</>,
};

/** Opt-in unredacted recordings (video, Playwright trace, HAR). Rendered for editors and admins only. */
function Recordings({ jobId }: { jobId: number }) {
  const { data, error, loading, reload } = useApi<RecordingLink[]>(`/jobs/${jobId}/recordings`);
  const dl = useAction();
  const download = (name: string) =>
    dl.run(async () => {
      // Signed links expire after 15 minutes: get a fresh one for each download.
      const fresh = await apiGet<RecordingLink[]>(`/jobs/${jobId}/recordings`);
      const link = fresh.find((r) => r.name === name);
      if (!link) throw new Error(`${name} is no longer on the server.`);
      downloadSignedLink(link.url, link.name);
    });
  return (
    <Section
      title="Recordings"
      id="recordings"
      actions={
        <Badge kind="warn" title="Stored unredacted: only editors and admins can see or download these files">
          unredacted · editors only
        </Badge>
      }
    >
      <Alert kind="warn">
        <strong>Unredacted.</strong> These files hold everything the browser saw and sent, including typed passwords,
        cookies, tokens and full page content. Only editors and admins can open them; share them with care.
      </Alert>
      {loading && !data ? (
        <Loading label="Loading recordings…" />
      ) : error && !data ? (
        <ErrorBox error={error} onRetry={reload} />
      ) : !data || data.length === 0 ? (
        <p className="muted">The recordings are no longer on the server.</p>
      ) : (
        <div className="table-wrap">
          <table className="table">
            <thead>
              <tr>
                <th scope="col">Recording</th>
                <th scope="col">Size</th>
                <th scope="col">How to open</th>
                <th scope="col">
                  <span className="sr-only">Download</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {data.map((r) => (
                <tr key={r.name}>
                  <th scope="row">
                    {r.label} <code>{r.name}</code> <Badge kind="warn">unredacted · editors only</Badge>
                  </th>
                  <td style={{ whiteSpace: "nowrap" }}>{fmtBytes(r.bytes)}</td>
                  <td className="small">{RECORDING_HOW[r.kind] ?? r.how_to_open}</td>
                  <td>
                    <button
                      type="button"
                      className="btn btn-small"
                      disabled={dl.busy}
                      onClick={() => download(r.name)}
                      aria-label={`Download ${r.label} (${r.name}, unredacted)`}
                    >
                      Download
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {dl.error && <Alert kind="error">{dl.error}</Alert>}
    </Section>
  );
}

/** Why the test browser blocked requests (NetworkEntry.reason), as the heading of each group. */
const BLOCKED_WHY: Record<string, string> = {
  scope: "blocked because they went outside the site being tested",
  read_only: "refused by the read-only test, which only loads pages (nothing reached the site)",
  robots: "not sent because the site's robots.txt disallows them",
  leaving: "refused as a page was being left",
  disabled: "blocked: the test browser turns these features off",
  unknown: "blocked by the test browser's rules",
};

function groupBlocked(list: NetworkEntry[]): Record<string, NetworkEntry[]> {
  const out: Record<string, NetworkEntry[]> = {};
  for (const b of list) (out[b.reason ?? "unknown"] ??= []).push(b);  // runs saved before reasons were recorded
  return out;
}

export default function JobDetail() {
  const { id } = useParams();
  const { data: job, error, loading, reload } = useApi<JobResult>(`/jobs/${id}`, (d) =>
    d && ["queued", "claimed", "running"].includes(d.status) ? 3000 : null,
  );
  const [zoom, setZoom] = useState<{ path: string; alt: string } | null>(null);
  const [showAllNet, setShowAllNet] = useState(false);
  const canSeeRecordings = useCan("editor");
  useDocumentTitle(job ? `Job ${job.job_id}` : "Job");

  if (loading && !job) return <Loading />;
  if (error && !job) return <ErrorBox error={error} onRetry={reload} />;
  if (!job) return null;

  const net = showAllNet ? job.network : job.network.filter((n) => !n.resource_type || ["document", "xhr", "fetch"].includes(n.resource_type));
  const inProgress = ["queued", "claimed", "running"].includes(job.status);
  const neverRan = job.status === "skipped" || job.status === "cancelled";
  const advisory = !!job.judge_advisory;
  const advisoryFails = advisory ? job.criteria.filter((c) => c.verdict === "fail" || c.verdict === "unclear").length : 0;
  const unjudged = job.criteria.filter((c) => c.verdict === "unjudged").length;
  const triedToWrite = job.events.some((e) => e.kind === "note" && e.action === "read_only");
  const judgeWhy =
    advisoryFails > 0
      ? `The advisory judge doubted ${advisoryFails} ${advisoryFails === 1 ? "criterion" : "criteria"}.`
      : unjudged > 0
        ? `${unjudged} plain-English ${unjudged === 1 ? "criterion was" : "criteria were"} not judged (no judge model ran).`
        : null;
  const reviewWhy = !job.needs_review
    ? null
    : [
        triedToWrite && "The agent tried to send data, which this read-only test refused (see the step timeline).",
        judgeWhy,
        !triedToWrite && !judgeWhy && "A check or judge verdict was unclear.",
      ]
        .filter(Boolean)
        .join(" ") + " A person should confirm the result.";

  return (
    <>
      <StaleNotice error={job && error ? error : null} />
      <PageHeader
        title={`${job.scenario_title || job.scenario_id} × ${job.agent}`}
        subtitle={
          <>
            <Link to={`/runs/${job.run_id}`}>Run #{job.run_id}</Link> · repetition {job.repetition} · job {job.job_id}
          </>
        }
      />

      <div className="grid grid-3">
        <section className="card stat-card" aria-labelledby="job-outcome">
          <h2 id="job-outcome" className="stat-title">
            Result
          </h2>
          <p className="stat-row">
            <StatusChip status={job.status} /> {job.outcome && <Badge kind="neutral">outcome: {job.outcome}</Badge>}
            {job.needs_review && <Badge kind="warn">needs human review</Badge>}
          </p>
          {inProgress && (
            <p className="muted" role="status">
              <span className="spinner inline-spinner" aria-hidden="true" />{" "}
              {job.status === "running" ? "Running" : "Waiting to start"}. This page refreshes until the job finishes.
            </p>
          )}
          {reviewWhy && <p className="small">{reviewWhy}</p>}
          {job.failure_class && (
            <p>
              <strong>{FAILURE_CLASS[job.failure_class]?.label ?? job.failure_class}:</strong>{" "}
              <span className="muted">{FAILURE_CLASS[job.failure_class]?.explain}</span>
            </p>
          )}
          {job.error &&
            (neverRan ? (
              <Alert kind="info">
                <strong>{job.status === "skipped" ? "Skipped" : "Cancelled"}:</strong> {job.error}
              </Alert>
            ) : (
              <Alert kind="error">{job.error}</Alert>
            ))}
          {job.status === "cancelled" && !job.error && <p className="muted">Cancelled before it finished.</p>}
        </section>
        <section className="card stat-card" aria-labelledby="job-stats">
          <h2 id="job-stats" className="stat-title">
            Effort
          </h2>
          <dl className="kv">
            <dt>Steps</dt>
            <dd>{job.steps}</dd>
            <dt>Duration</dt>
            <dd>{fmtDuration(job.duration_s)}</dd>
            <dt>Cost</dt>
            <dd>{fmtUsd(job.cost_usd)}</dd>
            <dt>Tokens</dt>
            <dd>
              {job.input_tokens.toLocaleString()} in / {job.output_tokens.toLocaleString()} out
            </dd>
          </dl>
        </section>
        <section className="card stat-card" aria-labelledby="job-meta">
          <h2 id="job-meta" className="stat-title">
            Provenance
          </h2>
          <dl className="kv">
            <dt>Agent model</dt>
            <dd>{job.model ?? "—"}</dd>
            <dt>Judge model</dt>
            <dd>{job.judge_model ?? "—"}</dd>
            <dt>Fidelity</dt>
            <dd>{FIDELITY_LABEL[job.fidelity] ?? job.fidelity}</dd>
            {job.network_type && job.network_type !== "unknown" && (
              <>
                <dt>Network</dt>
                <dd>{job.network_type}</dd>
              </>
            )}
            <dt>Final URL</dt>
            <dd className="break">{job.final_url ? <code>{job.final_url}</code> : "—"}</dd>
            <dt>Evidence folder</dt>
            <dd className="break">
              {job.evidence_dir ? (
                <>
                  <code>evidence/{job.evidence_dir}</code> <span className="muted small">in the server's data folder</span>
                </>
              ) : (
                "—"
              )}
            </dd>
          </dl>
        </section>
      </div>

      <Section title="Agent's final answer" id="answer">
        {job.answer ? (
          <blockquote className="answer answer-formatted">
            <AnswerText text={job.answer} />
          </blockquote>
        ) : inProgress ? (
          <p className="muted">No answer yet: the job hasn't finished.</p>
        ) : neverRan ? (
          <p className="muted">This job didn't run, so there is no answer.</p>
        ) : (
          <p className="muted">The agent gave no final answer.</p>
        )}
        {job.judge_summary && (
          <p>
            <strong>Judge summary:</strong> {job.judge_summary}
          </p>
        )}
      </Section>

      <div className="grid grid-2">
        <Section title="Plain-English criteria" id="criteria">
          {advisory && job.criteria.length > 0 && (
            <Alert kind="info">
              <strong>Advisory judge</strong>
              {job.judge_model ? <> (<code>{job.judge_model}</code>)</> : null}: its verdicts flag the job for human review, they
              don't fail it. The deterministic checks decide pass or fail.
            </Alert>
          )}
          {job.criteria.length === 0 ? (
            <p className="muted">No plain-English criteria for this scenario.</p>
          ) : (
            <ul className="verdict-list">
              {job.criteria.map((c, i) => (
                <li key={i}>
                  <div>
                    {advisory && (c.verdict === "fail" || c.verdict === "unclear") ? (
                      <Badge kind="warn" title="Advisory verdict: flags the job for review, doesn't fail it">
                        {c.verdict} · advisory
                      </Badge>
                    ) : (
                      <Badge kind={VERDICT_KIND[c.verdict]}>{c.verdict}</Badge>
                    )}{" "}
                    <span className="muted small">{c.kind === "must_not" ? "must not" : "expect"}</span>
                  </div>
                  <p className="criterion">{c.criterion}</p>
                  {c.reason && <p className="muted small">{c.reason}</p>}
                </li>
              ))}
            </ul>
          )}
        </Section>
        <Section title="Deterministic checks" id="checks">
          {job.checks.length === 0 ? (
            <p className="muted">No deterministic checks for this scenario.</p>
          ) : (
            <table className="table">
              <thead>
                <tr>
                  <th scope="col">Check</th>
                  <th scope="col">Result</th>
                  <th scope="col">Detail</th>
                </tr>
              </thead>
              <tbody>
                {job.checks.map((c, i) => (
                  <tr key={i}>
                    <th scope="row">
                      <code>{c.kind}</code>
                    </th>
                    <td>
                      <CheckIcon passed={c.passed} />
                    </td>
                    <td className="small">{c.detail}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </Section>
      </div>

      {job.interactions.length > 0 && (
        <Section title="Conversation with the simulated user" id="interactions">
          <ul className="interaction-list">
            {job.interactions.map((it, i) => (
              <li key={i}>
                <Badge kind="info">{it.kind}</Badge> <span className="muted small">at {fmtDuration(it.t)}</span>
                <p>
                  <strong>Agent:</strong> {it.question}
                </p>
                <p>
                  <strong>User:</strong> {it.response}
                </p>
              </li>
            ))}
          </ul>
        </Section>
      )}

      {canSeeRecordings && !inProgress && (job.recordings?.length ?? 0) > 0 && <Recordings jobId={job.job_id} />}

      <Section title={`Step timeline (${job.events.length})`} id="timeline">
        {job.events.length === 0 ? (
          <Empty title="No steps recorded" />
        ) : (
          <ol className="timeline">
            {job.events.map((ev) => (
              <li key={ev.i} className={`ev ev-${ev.kind}`}>
                <div className="ev-head">
                  <span className="ev-time">{fmtDuration(ev.t)}</span>
                  <strong>{EVENT_LABEL[ev.kind] ?? ev.kind}</strong>
                  {ev.action && <code>{ev.action}</code>}
                  {describeDetail(ev.detail) && <span className="muted small break">{describeDetail(ev.detail)}</span>}
                </div>
                {ev.text && <p className="ev-text">{ev.text}</p>}
                {ev.url && (
                  <p className="small break">
                    <code>{ev.url}</code>
                  </p>
                )}
                {ev.screenshot && (
                  <button
                    type="button"
                    className="thumb-btn"
                    onClick={() =>
                      setZoom({ path: evidencePath(job.run_id, job.job_id, ev.screenshot!), alt: `Screenshot at step ${ev.i}` })
                    }
                    aria-label={`Enlarge screenshot from step ${ev.i}`}
                  >
                    <EvidenceImage path={evidencePath(job.run_id, job.job_id, ev.screenshot)} alt={`Screenshot at step ${ev.i}`} className="thumb" />
                  </button>
                )}
              </li>
            ))}
          </ol>
        )}
      </Section>

      <Section title={`Site issues seen on visited pages (${job.page_issues.length})`} id="page-issues">
        {job.page_issues.length === 0 ? (
          <p className="muted">No issues detected on the pages this agent visited.</p>
        ) : (
          <ul className="issue-list">
            {job.page_issues.map((p, i) => (
              <li key={i} className={`issue sev-${p.severity}`}>
                <div className="issue-head">
                  <h3>{p.kind.replace(/_/g, " ")}</h3>
                  <SeverityBadge severity={p.severity} />
                  {p.wcag && <Badge>WCAG {p.wcag}</Badge>}
                </div>
                <p>{p.detail}</p>
                {p.selector && (
                  <p className="small">
                    Element: <code>{p.selector}</code>
                  </p>
                )}
                {p.fix && (
                  <p className="fix">
                    <strong>Fix:</strong> {p.fix}
                  </p>
                )}
                <p className="muted small break">
                  <code>{p.url}</code>
                </p>
              </li>
            ))}
          </ul>
        )}
      </Section>

      <Section
        title="Network"
        id="network"
        actions={
          <label className="inline-check">
            <input type="checkbox" checked={showAllNet} onChange={(e) => setShowAllNet(e.target.checked)} />
            Show all resources
          </label>
        }
      >
        {Object.entries(groupBlocked(job.blocked_requests)).map(([reason, list]) => (
          <Alert kind={reason === "scope" ? "warn" : "info"} key={reason}>
            <strong>
              {list.length} request{list.length === 1 ? "" : "s"} {BLOCKED_WHY[reason] ?? BLOCKED_WHY.unknown}
            </strong>
            <ul className="small">
              {list.slice(0, 20).map((b, i) => (
                <li key={i}>
                  <code>
                    {b.method} {b.url}
                  </code>
                </li>
              ))}
            </ul>
          </Alert>
        ))}
        {net.length === 0 ? (
          <p className="muted">No requests recorded.</p>
        ) : (
          <div className="table-wrap">
            <table className="table small">
              <thead>
                <tr>
                  <th scope="col">Time</th>
                  <th scope="col">Method</th>
                  <th scope="col">Status</th>
                  <th scope="col">Type</th>
                  <th scope="col">URL</th>
                </tr>
              </thead>
              <tbody>
                {net.slice(0, 300).map((n, i) => (
                  <tr key={i}>
                    <td>{fmtDuration(n.t)}</td>
                    <td>{n.method}</td>
                    <td className={n.status && n.status >= 400 ? "text-bad" : ""}>{n.status ?? "—"}</td>
                    <td>{n.resource_type ?? "—"}</td>
                    <td className="break">
                      <code>{n.url}</code>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>

      <Modal open={zoom !== null} title={zoom?.alt ?? "Screenshot"} onClose={() => setZoom(null)} wide>
        {zoom && <EvidenceImage path={zoom.path} alt={zoom.alt} className="zoomed" />}
      </Modal>
    </>
  );
}
