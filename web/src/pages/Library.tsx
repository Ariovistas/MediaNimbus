import { useMemo, useState } from "react";
import { api, type Job } from "../api";
import { captionStatus, formatBytes, formatTime, isActive, relativeTime, stateInfo } from "../lib";
import { Card, Empty, ErrorNote, StatusBadge, useLoad } from "../ui";

const FILTERS: [string, string][] = [["all", "All"], ["active", "In progress"], ["ready", "Ready"], ["problems", "Needs attention"]];

export function Library() {
  const { data, error, reload } = useLoad(() => api.jobs(), [], (d) => (d?.jobs.some((j) => isActive(j.state)) ? 2000 : 15000));
  const [filter, setFilter] = useState("all");
  const [q, setQ] = useState("");
  const jobs = useMemo(() => {
    const all = data?.jobs ?? [];
    return all.filter((j) => {
      const tone = stateInfo(j.state).tone;
      if (filter === "active" && !isActive(j.state)) return false;
      if (filter === "ready" && tone !== "ok" && tone !== "warn") return false;
      if (filter === "problems" && tone !== "bad" && tone !== "warn") return false;
      return !q || j.filename.toLowerCase().includes(q.toLowerCase()) || j.job_id.includes(q);
    });
  }, [data, filter, q]);
  const counts = useMemo(() => {
    const all = data?.jobs ?? [];
    return { active: all.filter((j) => isActive(j.state)).length, ready: all.filter((j) => stateInfo(j.state).tone === "ok").length, total: all.length };
  }, [data]);

  return (
    <>
      <div className="page-head">
        <div>
          <h1>Library</h1>
          <p className="muted">
            {counts.total} videos · {counts.ready} ready · {counts.active} in progress
          </p>
        </div>
        <a className="button primary" href="#/upload">
          ⇪ Upload video
        </a>
      </div>
      <div className="toolbar">
        <div className="segmented" role="tablist" aria-label="Filter jobs">
          {FILTERS.map(([k, label]) => (
            <button key={k} role="tab" aria-selected={filter === k} onClick={() => setFilter(k)}>
              {label}
            </button>
          ))}
        </div>
        <input type="search" placeholder="Search by name or job id" value={q} onChange={(e) => setQ(e.target.value)} aria-label="Search" />
      </div>
      <ErrorNote error={error} onRetry={reload} />
      <Card>
        {data && jobs.length === 0 ? (
          <Empty>
            {counts.total === 0 ? (
              <>
                No videos yet. <a href="#/upload">Upload one</a> or run <code>medianimbus demo</code>.
              </>
            ) : (
              "Nothing matches this filter."
            )}
          </Empty>
        ) : (
          <table className="table">
            <thead>
              <tr>
                <th>Video</th>
                <th>Status</th>
                <th>Length</th>
                <th>Renditions</th>
                <th>Captions</th>
                <th>Updated</th>
              </tr>
            </thead>
            <tbody>
              {jobs.map((j) => (
                <Row key={j.job_id} j={j} />
              ))}
            </tbody>
          </table>
        )}
      </Card>
    </>
  );
}

function Row({ j }: { j: Job }) {
  const href = `#/jobs/${j.job_id}`;
  return (
    <tr onClick={() => (location.hash = href)} className="clickable">
      <td>
        <a href={href} className="strong">
          {j.filename}
        </a>
        <div className="muted small">
          {j.job_id} · {formatBytes(j.source.size)}
        </div>
      </td>
      <td>
        <StatusBadge state={j.state} />
        {j.attempt > 1 && <span className="muted small"> attempt {j.attempt}</span>}
      </td>
      <td>{j.probe ? formatTime(j.probe.duration_s, false) : "–"}</td>
      <td className="small">{j.renditions?.map((r) => r.split(" ")[0]).join(" · ") ?? "–"}</td>
      <td className="small">{captionStatus(j.state, j.options.speech, j.captions?.review_status)}</td>
      <td className="muted small">{relativeTime(j.updated_at)}</td>
    </tr>
  );
}

export function reviewLabel(s: string | null | undefined) {
  return { machine_generated: "◌ machine, unreviewed", owner_edited: "✎ edited", reviewed: "✓ reviewed" }[s ?? ""] ?? "–";
}
