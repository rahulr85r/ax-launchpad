// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { Link, useParams } from "react-router-dom";
import { type Pack, type PackSummary } from "../api";
import { useApi, useCan, useDocumentTitle } from "../hooks";
import { Badge, CATEGORY_LABEL, Empty, ErrorBox, Loading, PageHeader, Section } from "../components/ui";

function PackDetail({ name }: { name: string }) {
  const { data, error, loading, reload } = useApi<Pack>(`/packs/${encodeURIComponent(name)}`);
  if (loading && !data) return <Loading />;
  if (error && !data) return <ErrorBox error={error} onRetry={reload} />;
  if (!data) return null;
  return (
    <>
      <Section title={data.title} id="pack-detail">
        <p>{data.description}</p>
        {data.facts.length > 0 && (
          <>
            <h3>Facts this pack needs</h3>
            <table className="table">
              <thead>
                <tr>
                  <th scope="col">Key</th>
                  <th scope="col">What it is</th>
                  <th scope="col">Example</th>
                </tr>
              </thead>
              <tbody>
                {data.facts.map((f) => (
                  <tr key={f.key}>
                    <th scope="row">
                      <code>{f.key}</code> {f.sensitive && <Badge kind="warn">sensitive</Badge>}
                    </th>
                    <td>{f.description}</td>
                    <td>{f.example ? <code>{f.example}</code> : "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </>
        )}
      </Section>
      <Section title={`Scenarios (${data.scenarios.length})`} id="pack-scenarios">
        <ul className="scenario-cards">
          {data.scenarios.map((s) => (
            <li key={s.id} className="scenario-card">
              <div className="issue-head">
                <h3>{s.title ?? s.id}</h3>
                <Badge>{CATEGORY_LABEL[s.category] ?? s.category}</Badge>
                {s.auth !== "none" && <Badge kind="info">login: {s.auth}</Badge>}
                {(s.tags ?? []).map((t) => (
                  <Badge key={t} kind="neutral">
                    #{t}
                  </Badge>
                ))}
              </div>
              <p>
                <strong>Task:</strong> {s.task}
              </p>
              {s.why && (
                <p className="muted">
                  <strong>Why it matters:</strong> {s.why}
                </p>
              )}
              {((s.expect ?? []).length > 0 || (s.must_not ?? []).length > 0) && (
                <details>
                  <summary>Pass criteria</summary>
                  <ul>
                    {(s.expect ?? []).map((e, i) => (
                      <li key={`e${i}`}>Expect: {e}</li>
                    ))}
                    {(s.must_not ?? []).map((e, i) => (
                      <li key={`m${i}`}>Must not: {e}</li>
                    ))}
                    {(s.checks ?? []).map((c, i) => (
                      <li key={`c${i}`}>
                        Check: <code>{JSON.stringify(c)}</code>
                      </li>
                    ))}
                  </ul>
                </details>
              )}
              <p className="muted small">
                id <code>{s.id}</code>
              </p>
            </li>
          ))}
        </ul>
      </Section>
    </>
  );
}

export default function Packs() {
  const { pack } = useParams();
  useDocumentTitle(pack ? `Pack: ${pack}` : "Industry packs");
  const canEdit = useCan("editor");
  const { data, error, loading, reload } = useApi<PackSummary[]>("/packs");
  return (
    <>
      <PageHeader
        title="Industry packs"
        subtitle="Ready-made scenarios for common customer journeys. Start with a pack, then add your own scenarios."
        actions={
          canEdit && (
            <Link to="/suites/new" className="btn btn-primary">
              New suite from a pack
            </Link>
          )
        }
      />
      <nav aria-label="Packs" className="pack-tabs">
        {loading && !data ? (
          <Loading />
        ) : error && !data ? (
          <ErrorBox error={error} onRetry={reload} />
        ) : !data || data.length === 0 ? (
          <Empty title="No packs installed" />
        ) : (
          <ul>
            {data.map((p) => (
              <li key={p.pack}>
                <Link to={`/packs/${p.pack}`} className={`pack-tab ${pack === p.pack ? "active" : ""}`} aria-current={pack === p.pack ? "page" : undefined}>
                  <strong>{p.title}</strong>
                  <span className="muted small">{p.scenario_count} scenarios</span>
                </Link>
              </li>
            ))}
          </ul>
        )}
      </nav>
      {pack ? (
        <PackDetail name={pack} />
      ) : (
        data &&
        data.length > 0 && (
          <div className="grid grid-3">
            {data.map((p) => (
              <article key={p.pack} className="card">
                <h2>
                  <Link to={`/packs/${p.pack}`}>{p.title}</Link>
                </h2>
                <p>{p.description}</p>
                <p className="muted small">
                  {p.scenario_count} scenarios · {p.facts.length} facts to fill in
                </p>
              </article>
            ))}
          </div>
        )
      )}
    </>
  );
}
