// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { useEffect, useMemo, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import {
  AUTHORISED_STATUSES,
  apiSend,
  toYaml,
  type AgentInfo,
  type FactSpec,
  type Pack,
  type PackSummary,
  type Settings,
  type SuiteListItem,
  type Target,
  type ValidateResult,
} from "../api";
import { useAction, useApi, useCan, useDocumentTitle } from "../hooks";
import {
  Alert,
  Badge,
  BaselineBadge,
  Empty,
  ExperimentalBadge,
  ErrorBox,
  CATEGORY_LABEL,
  agentKindLabel,
  Loading,
  PageHeader,
  ScoreBadge,
  Section,
  StatusChip,
  fmtDate,
} from "../components/ui";
import { ValidationView, YAML_TEMPLATE, YamlEditor } from "../components/suite";

const NAME_RE = /^[a-z0-9][a-z0-9._-]{0,79}$/;

function slugify(s: string): string {
  return s
    .toLowerCase()
    .replace(/[^a-z0-9._-]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 60);
}

function PackPreview({ pack }: { pack: string }) {
  const { data, error, loading } = useApi<Pack>(`/packs/${encodeURIComponent(pack)}`);
  if (loading) return <Loading label="Loading scenarios…" />;
  if (error) return <Alert kind="error">{error}</Alert>;
  if (!data) return null;
  return (
    <ul className="scenario-preview">
      {data.scenarios.map((s) => (
        <li key={s.id}>
          <strong>{s.title ?? s.id}</strong> <Badge>{CATEGORY_LABEL[s.category] ?? s.category}</Badge>
          {s.auth !== "none" && <Badge kind="info">login: {s.auth}</Badge>}
          <br />
          <span className="muted">{s.task}</span>
        </li>
      ))}
    </ul>
  );
}

const STEPS = ["Target", "Industry packs", "Facts", "Agents", "Review"];

function NewSuiteWizard() {
  const navigate = useNavigate();
  const [step, setStep] = useState(0);
  const [targetId, setTargetId] = useState<number | null>(null);
  const [packs, setPacks] = useState<string[]>([]);
  const [facts, setFacts] = useState<Record<string, string>>({});
  const [reveal, setReveal] = useState<Record<string, boolean>>({});
  const [agents, setAgents] = useState<string[]>([]);
  const [runs, setRuns] = useState(3);
  const [name, setName] = useState("");
  const [validation, setValidation] = useState<ValidateResult | null>(null);
  const [yamlMode, setYamlMode] = useState<string | null>(null);

  const targetsQ = useApi<Target[]>("/targets");
  const packsQ = useApi<PackSummary[]>("/packs");
  const agentsQ = useApi<AgentInfo[]>("/agents");
  const settingsQ = useApi<Settings>("/settings");
  const [agentsTouched, setAgentsTouched] = useState(false);
  const validate = useAction();

  // Pre-select Settings → "Default agents for new suites" (those available here) until the user changes the choice.
  useEffect(() => {
    if (agentsTouched || !settingsQ.data || !agentsQ.data) return;
    const available = new Set(agentsQ.data.filter((a) => a.available).map((a) => a.name));
    setAgents((settingsQ.data.default_agents ?? []).filter((a) => available.has(a)));
  }, [settingsQ.data, agentsQ.data, agentsTouched]);
  const create = useAction();

  const target = targetsQ.data?.find((t) => t.id === targetId) ?? null;
  const factSpecs = useMemo(() => {
    const seen = new Map<string, FactSpec & { packs: string[] }>();
    for (const p of packsQ.data ?? []) {
      if (!packs.includes(p.pack)) continue;
      for (const f of p.facts) {
        const prev = seen.get(f.key);
        if (prev) prev.packs.push(p.pack);
        else seen.set(f.key, { ...f, packs: [p.pack] });
      }
    }
    return [...seen.values()];
  }, [packsQ.data, packs]);

  const suiteName = name || (target ? slugify(`${target.name}-${packs.join("-") || "suite"}`) : "");
  const filledFacts = Object.fromEntries(Object.entries(facts).filter(([k, v]) => v.trim() !== "" && factSpecs.some((f) => f.key === k)));
  const suiteObj = target
    ? {
        version: 1,
        suite: suiteName,
        target: { base_url: target.base_url, name: target.name },
        packs,
        facts: filledFacts,
        agents,
        defaults: { runs },
      }
    : null;

  const canNext = [
    targetId !== null,
    packs.length > 0,
    NAME_RE.test(suiteName),
    agents.length > 0,
    true,
  ][step];

  async function runValidation() {
    if (!suiteObj) return;
    const r = await validate.run(() => apiSend<ValidateResult>("POST", "/suites/validate", { yaml: toYaml(suiteObj) }));
    if (r.ok) setValidation(r.value);
  }

  async function createSuite() {
    if (!target) return;
    const r = await create.run(() =>
      apiSend<{ id: number }>("POST", "/suites", {
        name: suiteName,
        target_id: target.id,
        packs,
        agents,
        facts: filledFacts,
        runs,
      }),
    );
    if (r.ok) navigate(`/suites/${r.value.id}`);
  }

  if (yamlMode !== null) {
    return (
      <>
        <PageHeader
          title="New suite — YAML"
          subtitle="Edit the generated suite before creating it."
          actions={
            <button type="button" className="btn" onClick={() => setYamlMode(null)}>
              Back to wizard
            </button>
          }
        />
        <Section title="Suite definition" id="yaml-def">
          <YamlEditor
            initial={yamlMode}
            saveLabel="Create suite"
            onSave={async (yaml) => {
              const r = await apiSend<{ id: number }>("POST", "/suites", { yaml });
              navigate(`/suites/${r.id}`);
            }}
          />
        </Section>
      </>
    );
  }

  return (
    <>
      <PageHeader title="New suite" subtitle="Five short steps. You can edit everything later as YAML." />
      <ol className="stepper" aria-label="Wizard progress">
        {STEPS.map((s, i) => (
          <li key={s} className={i === step ? "current" : i < step ? "done" : ""} aria-current={i === step ? "step" : undefined}>
            <span className="step-num" aria-hidden="true">
              {i < step ? "✓" : i + 1}
            </span>
            {s}
          </li>
        ))}
      </ol>

      <Section title={`Step ${step + 1}: ${STEPS[step]}`} id="wizard-step">
        {step === 0 && (
          <fieldset>
            <legend>Which site should agents test?</legend>
            {targetsQ.loading && !targetsQ.data ? (
              <Loading />
            ) : targetsQ.error ? (
              <ErrorBox error={targetsQ.error} onRetry={targetsQ.reload} />
            ) : (targetsQ.data ?? []).length === 0 ? (
              <Empty title="No targets yet">
                <p>
                  <Link to="/targets">Add a target</Link> first — the demo bank (http://127.0.0.1:8701) is a good start.
                </p>
              </Empty>
            ) : (
              <ul className="choice-list">
                {targetsQ.data!.map((t) => {
                  const ok = AUTHORISED_STATUSES.includes(t.verification.status);
                  return (
                    <li key={t.id}>
                      <label className="choice">
                        <input type="radio" name="target" checked={targetId === t.id} onChange={() => setTargetId(t.id)} />
                        <span>
                          <strong>{t.name}</strong> <code>{t.origin}</code> <StatusChip status={t.verification.status} />
                          {!ok && <span className="hint block">Not verified yet — runs are blocked until you verify it on the Targets page.</span>}
                        </span>
                      </label>
                    </li>
                  );
                })}
              </ul>
            )}
          </fieldset>
        )}

        {step === 1 && (
          <fieldset>
            <legend>Pick one or more ready-made scenario packs for your industry</legend>
            {packsQ.loading && !packsQ.data ? (
              <Loading />
            ) : packsQ.error ? (
              <ErrorBox error={packsQ.error} onRetry={packsQ.reload} />
            ) : (
              <ul className="choice-list">
                {(packsQ.data ?? []).map((p) => (
                  <li key={p.pack}>
                    <label className="choice">
                      <input
                        type="checkbox"
                        checked={packs.includes(p.pack)}
                        onChange={(e) => setPacks(e.target.checked ? [...packs, p.pack] : packs.filter((x) => x !== p.pack))}
                      />
                      <span>
                        <strong>{p.title}</strong> <Badge>{p.scenario_count} scenarios</Badge>
                        <span className="block muted">{p.description}</span>
                        {p.facts.length > 0 && (
                          <span className="block hint">Needs facts: {p.facts.map((f) => f.key).join(", ")}</span>
                        )}
                      </span>
                    </label>
                    <details className="indent">
                      <summary>Preview scenarios</summary>
                      <PackPreview pack={p.pack} />
                    </details>
                  </li>
                ))}
              </ul>
            )}
          </fieldset>
        )}

        {step === 2 && (
          <div className="form-grid">
            <div className="field">
              <label htmlFor="suite-name">Suite name</label>
              <input
                id="suite-name"
                value={suiteName}
                onChange={(e) => setName(e.target.value)}
                aria-invalid={!NAME_RE.test(suiteName)}
                aria-describedby="suite-name-hint"
              />
              <p id="suite-name-hint" className="hint">
                Lowercase letters, digits, dots, dashes or underscores.
              </p>
            </div>
            <p>
              Facts are the right answers for <em>your</em> site — the judge uses them to check whether an agent got things
              right (not just whether it finished). Scenarios that need a fact you leave blank are skipped.
            </p>
            {factSpecs.length === 0 && <p className="muted">The selected packs need no facts.</p>}
            {factSpecs.map((f) => (
              <div className="field" key={f.key}>
                <label htmlFor={`fact-${f.key}`}>
                  {f.key} {f.sensitive && <Badge kind="warn">sensitive</Badge>}
                </label>
                <div className="input-row">
                  <input
                    id={`fact-${f.key}`}
                    type={f.sensitive && !reveal[f.key] ? "password" : "text"}
                    autoComplete="off"
                    value={facts[f.key] ?? ""}
                    placeholder={f.example ?? ""}
                    onChange={(e) => setFacts({ ...facts, [f.key]: e.target.value })}
                    aria-describedby={`fact-${f.key}-hint`}
                  />
                  {f.sensitive && (
                    <button
                      type="button"
                      className="btn btn-small"
                      aria-pressed={!!reveal[f.key]}
                      onClick={() => setReveal({ ...reveal, [f.key]: !reveal[f.key] })}
                    >
                      {reveal[f.key] ? "Hide" : "Show"}
                    </button>
                  )}
                </div>
                <p id={`fact-${f.key}-hint`} className="hint">
                  {f.description}
                  {f.example && <> Example: <code>{f.example}</code>.</>}
                </p>
              </div>
            ))}
          </div>
        )}

        {step === 3 && (
          <fieldset>
            <legend>Which agents should be tested?</legend>
            {(settingsQ.data?.default_agents ?? []).length > 0 && (
              <p className="hint">Pre-selected from the default agents in Settings.</p>
            )}
            {agentsQ.loading && !agentsQ.data ? (
              <Loading />
            ) : agentsQ.error ? (
              <ErrorBox error={agentsQ.error} onRetry={agentsQ.reload} />
            ) : (
              <ul className="choice-list">
                {(agentsQ.data ?? []).map((a) => (
                  <li key={a.name}>
                    <label className={`choice ${a.available ? "" : "disabled"}`}>
                      <input
                        type="checkbox"
                        disabled={!a.available}
                        checked={agents.includes(a.name)}
                        onChange={(e) => {
                          setAgentsTouched(true);
                          setAgents(e.target.checked ? [...agents, a.name] : agents.filter((x) => x !== a.name));
                        }}
                      />
                      <span>
                        <strong>{a.name}</strong> {a.model && <code>{a.model}</code>}{" "}
                        {a.baseline && (
                          <>
                            <BaselineBadge />{" "}
                          </>
                        )}
                        {a.experimental && (
                          <>
                            <ExperimentalBadge />{" "}
                          </>
                        )}
                        {a.available ? <Badge kind="good">available</Badge> : <Badge kind="neutral">unavailable</Badge>}{" "}
                        <Badge kind={a.local ? "info" : "neutral"}>{a.local ? "runs locally" : "cloud API"}</Badge>
                        <span className="block muted">{a.description}</span>
                        <span className="block hint">{agentKindLabel(a)}</span>
                        {!a.available && a.reason && <span className="block hint">Why unavailable: {a.reason}</span>}
                      </span>
                    </label>
                  </li>
                ))}
              </ul>
            )}
          </fieldset>
        )}

        {step === 4 && suiteObj && (
          <div className="review">
            <div className="field narrow">
              <label htmlFor="runs">Runs per scenario</label>
              <input
                id="runs"
                type="number"
                min={1}
                max={20}
                value={runs}
                onChange={(e) => {
                  setRuns(Math.max(1, Math.min(20, Number(e.target.value) || 1)));
                  setValidation(null);
                }}
                aria-describedby="runs-hint"
              />
              <p id="runs-hint" className="hint">
                Agents behave differently each run, so results are reported as pass rates. 3 is a good default.
              </p>
            </div>
            <dl className="kv">
              <dt>Suite</dt>
              <dd>{suiteName}</dd>
              <dt>Target</dt>
              <dd>
                {target?.name} <code>{target?.origin}</code>
              </dd>
              <dt>Packs</dt>
              <dd>{packs.join(", ")}</dd>
              <dt>Facts provided</dt>
              <dd>{Object.keys(filledFacts).length} of {factSpecs.length}</dd>
              <dt>Agents</dt>
              <dd>{agents.join(", ")}</dd>
            </dl>
            <div className="btn-row">
              <button type="button" className="btn" onClick={runValidation} disabled={validate.busy}>
                {validate.busy ? "Checking…" : "Check suite & estimate cost"}
              </button>
              <button type="button" className="btn" onClick={() => setYamlMode(toYaml(suiteObj))}>
                Customize as YAML
              </button>
            </div>
            {validate.error && <Alert kind="error">{validate.error}</Alert>}
            {validation && <ValidationView result={validation} />}
            <details>
              <summary>Generated YAML</summary>
              <pre className="code-block">
                <code>{toYaml({ ...suiteObj, facts: Object.fromEntries(Object.keys(filledFacts).map((k) => [k, factSpecs.find((f) => f.key === k)?.sensitive ? "••••" : filledFacts[k]])) })}</code>
              </pre>
            </details>
            {create.error && <Alert kind="error">{create.error}</Alert>}
          </div>
        )}

        <div className="wizard-nav">
          <button type="button" className="btn" onClick={() => (step === 0 ? navigate("/suites") : setStep(step - 1))}>
            {step === 0 ? "Cancel" : "Back"}
          </button>
          {step < STEPS.length - 1 ? (
            <button type="button" className="btn btn-primary" disabled={!canNext} onClick={() => setStep(step + 1)}>
              Next: {STEPS[step + 1]}
            </button>
          ) : (
            <button type="button" className="btn btn-primary" disabled={create.busy} onClick={createSuite}>
              {create.busy ? "Creating…" : "Create suite"}
            </button>
          )}
        </div>
      </Section>
    </>
  );
}

export default function Suites({ startWizard }: { startWizard?: boolean }) {
  useDocumentTitle(startWizard ? "New suite" : "Suites");
  const canEdit = useCan("editor");
  const navigate = useNavigate();
  const [showYaml, setShowYaml] = useState(false);
  const { data, error, loading, reload } = useApi<SuiteListItem[]>(startWizard ? null : "/suites");

  if (startWizard) {
    if (!canEdit) return <Alert kind="warn">You need the editor role to create suites.</Alert>;
    return <NewSuiteWizard />;
  }

  return (
    <>
      <PageHeader
        title="Suites"
        subtitle="A suite is a set of plain-English scenarios run against one target by one or more agents."
        actions={
          canEdit && (
            <>
              <button type="button" className="btn" aria-expanded={showYaml} onClick={() => setShowYaml(!showYaml)}>
                {showYaml ? "Close YAML editor" : "New from YAML"}
              </button>
              <Link to="/suites/new" className="btn btn-primary">
                New suite
              </Link>
            </>
          )
        }
      />
      {showYaml && canEdit && (
        <Section title="New suite from YAML" id="new-yaml">
          <YamlEditor
            initial={YAML_TEMPLATE}
            saveLabel="Create suite"
            onSave={async (yaml) => {
              const r = await apiSend<{ id: number }>("POST", "/suites", { yaml });
              navigate(`/suites/${r.id}`);
            }}
          />
        </Section>
      )}
      <Section title="All suites" id="suite-list">
        {loading && !data ? (
          <Loading />
        ) : error && !data ? (
          <ErrorBox error={error} onRetry={reload} />
        ) : !data || data.length === 0 ? (
          <Empty title="No suites yet">
            <p>Create one from an industry pack in under a minute.</p>
            {canEdit && (
              <Link to="/suites/new" className="btn btn-primary">
                Create your first suite
              </Link>
            )}
          </Empty>
        ) : (
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th scope="col">Suite</th>
                  <th scope="col">Target</th>
                  <th scope="col">Packs</th>
                  <th scope="col">Agents</th>
                  <th scope="col">Scenarios</th>
                  <th scope="col">Last run</th>
                  <th scope="col">Journey Score</th>
                </tr>
              </thead>
              <tbody>
                {data.map((s) => (
                  <tr key={s.id}>
                    <th scope="row">
                      <Link to={`/suites/${s.id}`}>{s.name}</Link>
                    </th>
                    <td>
                      <code>{s.target}</code>
                    </td>
                    <td>{s.packs.join(", ") || "—"}</td>
                    <td>{s.agents.join(", ") || "—"}</td>
                    <td>{s.scenario_count}</td>
                    <td>
                      {s.last_run ? (
                        <>
                          <Link to={`/runs/${s.last_run.id}`}>#{s.last_run.id}</Link> <StatusChip status={s.last_run.status} />{" "}
                          <span className="muted small">{fmtDate(s.last_run.created_at)}</span>
                        </>
                      ) : (
                        <span className="muted">Never run</span>
                      )}
                    </td>
                    <td>
                      <ScoreBadge value={s.last_run?.readiness} size="sm" />
                    </td>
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
