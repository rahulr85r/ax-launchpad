// SPDX-FileCopyrightText: 2026 Rahul R
// SPDX-License-Identifier: Apache-2.0

import { type AgentInfo } from "../api";
import { useApi, useDocumentTitle } from "../hooks";
import { Badge, BaselineBadge, Empty, ErrorBox, ExperimentalBadge, Loading, PageHeader, Section, agentKindLabel } from "../components/ui";

export default function Agents() {
  useDocumentTitle("Agents");
  const { data, error, loading, reload } = useApi<AgentInfo[]>("/agents");
  const available = (data ?? []).filter((a) => a.available).length;
  return (
    <>
      <PageHeader
        title="Agents"
        subtitle="The agents you can test against. Add your own in axl.yaml (any model, any adapter) — see docs/WRITING_TESTS.md."
      />
      <Section title={data ? `${available} of ${data.length} available` : "Catalog"} id="agents">
        {loading && !data ? (
          <Loading />
        ) : error && !data ? (
          <ErrorBox error={error} onRetry={reload} />
        ) : !data || data.length === 0 ? (
          <Empty title="No agents configured" />
        ) : (
          <div className="table-wrap">
            <table className="table">
              <thead>
                <tr>
                  <th scope="col">Agent</th>
                  <th scope="col">Adapter / model</th>
                  <th scope="col">Where it runs</th>
                  <th scope="col">Fidelity</th>
                  <th scope="col">Status</th>
                </tr>
              </thead>
              <tbody>
                {data.map((a) => (
                  <tr key={a.name}>
                    <th scope="row">
                      {a.name} {a.baseline && <BaselineBadge />} {a.experimental && <ExperimentalBadge />}
                      {a.description && <span className="muted small block">{a.description}</span>}
                    </th>
                    <td>
                      <code>{a.adapter}</code>
                      {a.model && (
                        <>
                          {" "}
                          · <code>{a.model}</code>
                        </>
                      )}
                    </td>
                    <td>
                      <Badge kind={a.local ? "info" : "neutral"}>{a.local ? "locally — data stays here" : "cloud API"}</Badge>
                    </td>
                    <td className="small">{agentKindLabel(a)}</td>
                    <td>
                      {a.available ? <Badge kind="good">available</Badge> : <Badge>unavailable</Badge>}
                      {!a.available && a.reason && <span className="muted small block">{a.reason}</span>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>
      <Section title="About fidelity" id="fidelity">
        <p>
          Every result is labelled with how it was produced. <strong>Simulated</strong> agents run the same model as the real
          product inside our sandboxed browser — they show whether an agent can understand your site and finish the task, but
          not whether the real product's network identity gets through your bot defenses. Live and observed modes answer that.
        </p>
        <p>
          <strong>Baselines</strong> (marked <em>baseline · not AI</em>) replay scripted reference journeys. They prove a journey is
          passable and that the checks work with no model access, but they are not AI agents and never count towards the Journey
          Score or the agent leaderboard.
        </p>
      </Section>
    </>
  );
}
