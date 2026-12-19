import { useMemo, useState } from "react";
import { api } from "../api";
import { relativeTime } from "../lib";
import { Card, Empty, ErrorNote, useLoad } from "../ui";

export function Audit() {
  const a = useLoad(() => api.audit(), [], () => 10000);
  const [q, setQ] = useState("");
  const rows = useMemo(
    () => (a.data?.records ?? []).filter((r) => !q || `${r.action} ${r.target} ${r.result} ${r.actor} ${r.trace_id}`.includes(q)),
    [a.data, q],
  );
  return (
    <>
      <div className="page-head">
        <div>
          <h1>Audit log</h1>
          <p className="muted">Every action on your jobs, with the trace id that ties it to logs and errors.</p>
        </div>
        <input type="search" placeholder="Filter (action, job, trace id)" value={q} onChange={(e) => setQ(e.target.value)} aria-label="Filter audit" />
      </div>
      <ErrorNote error={a.error} onRetry={a.reload} />
      <Card>
        {rows.length === 0 ? (
          <Empty>No audit records.</Empty>
        ) : (
          <table className="table compact">
            <thead>
              <tr>
                <th>When</th>
                <th>Action</th>
                <th>Target</th>
                <th>Result</th>
                <th>Reason</th>
                <th>Trace</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((r, i) => (
                <tr key={i}>
                  <td className="muted small" title={new Date(r.at * 1000).toLocaleString()}>
                    {relativeTime(r.at)}
                  </td>
                  <td className="mono small">{r.action}</td>
                  <td className="small">
                    {r.target.startsWith("job_") ? <a href={`#/jobs/${r.target}`}>{r.target}</a> : r.target}
                  </td>
                  <td>
                    <span className={`badge tone-${r.result === "ok" ? "ok" : "bad"}`}>{r.result === "ok" ? "✓ ok" : `✕ ${r.result}`}</span>
                  </td>
                  <td className="small">{r.reason ?? ""}</td>
                  <td className="mono small">{r.trace_id ?? ""}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </Card>
    </>
  );
}
