import { api, type Job } from "../api";
import { formatUsd, relativeTime } from "../lib";
import { Card, ErrorNote, Hash, KV, Note, useLoad } from "../ui";

const ROWS = ["compute", "storage", "requests", "orchestration", "speech", "model", "cdn", "contingency"];

export function CostTab({ job }: { job: Job }) {
  const c = useLoad(() => api.cost(job.job_id), [job.job_id, job.revision]);
  if (c.error) return <ErrorNote error={c.error} onRetry={c.reload} />;
  if (!c.data) return <p className="muted">Loading…</p>;
  const d = c.data;
  const est = d.estimated ?? {};
  const max = Math.max(...ROWS.map((r) => Number(est[r] ?? 0)), 1e-9);
  return (
    <>
      <div className="stats">
        <Stat label="Estimated at admission" value={formatUsd(est.total)} />
        <Stat label="Still reserved" value={formatUsd(d.reserved)} />
        <Stat label="Measured (wall time × rate card)" value={formatUsd(d.measured)} />
        <Stat label="Actual billed" value={d.actual ? formatUsd(d.actual) : "not connected"} />
      </div>
      <Note>{d.rate_card.note}</Note>
      {d.rate_card.problem && <Note tone="warn">{d.rate_card.problem}</Note>}
      <Card title="Estimate by component">
        <div className="bars" role="table" aria-label="Estimated cost by component">
          {ROWS.map((r) => (
            <div className="bar-row" role="row" key={r}>
              <span role="cell">{r}</span>
              <span role="cell" className="bar-track">
                <span className="bar-fill" style={{ width: `${(Number(est[r] ?? 0) / max) * 100}%` }} />
              </span>
              <span role="cell" className="mono">
                {formatUsd(est[r])}
              </span>
            </div>
          ))}
        </div>
        <p className="muted small">{d.actual_note}</p>
      </Card>
      <Card title="Ledger">
        <table className="table compact">
          <thead>
            <tr>
              <th>Entry</th>
              <th>Amount</th>
              <th>Note</th>
              <th>Rate card</th>
              <th>When</th>
            </tr>
          </thead>
          <tbody>
            {d.ledger.map((l, i) => (
              <tr key={i}>
                <td>{l.kind}</td>
                <td className="mono">{formatUsd(l.amount)}</td>
                <td className="small">{l.note}</td>
                <td>
                  <Hash value={l.rate_card_hash} n={8} />
                </td>
                <td className="muted small">{relativeTime(l.at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </Card>
      <Card title="Budget">
        <KV
          items={[
            ["Rate card", `${d.rate_card.name} (${d.rate_card.region}) · as of ${d.rate_card.as_of}`],
            ["Cap", formatUsd(d.budget.cap)],
            ["Reserved now", formatUsd(d.budget.reserved)],
            ["Jobs admitted", `${d.budget.admitted_jobs} of ${d.budget.max_jobs}`],
          ]}
        />
      </Card>
    </>
  );
}

export function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="stat">
      <div className="stat-value">{value}</div>
      <div className="muted small">{label}</div>
    </div>
  );
}
