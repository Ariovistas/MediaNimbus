import { useRef, useState } from "react";
import { api, type Job } from "../api";
import { actionsFor, captionStatus, describeDetail, formatBytes, formatTime, isActive, isReady, relativeTime, routeHref, stateInfo, type Route } from "../lib";
import { Card, ErrorNote, Hash, KV, Note, StatusBadge, useLoad } from "../ui";
import { CaptionsTab } from "./Captions";
import { CostTab } from "./Cost";
import { DeleteTab } from "./Delete";
import { reviewLabel } from "./Library";
import { Player, type PlayerHandle } from "./Player";
import { SummaryTab } from "./Summary";

type Tab = Extract<Route, { page: "job" }>["tab"];
const TABS: [Tab, string][] = [["overview", "Overview"], ["captions", "Captions"], ["summary", "Summary"], ["cost", "Cost"], ["delete", "Delete"]];

export function JobDetail({ id, tab }: { id: string; tab: Tab }) {
  const job = useLoad(() => api.job(id), [id], (d) => (d && isActive(d.state) ? 1500 : null));
  const j = job.data;
  const player = useRef<PlayerHandle>(null);
  const [time, setTime] = useState(0);
  const seek = (t: number) => {
    if (tab !== "overview" && tab !== "summary" && tab !== "captions") location.hash = routeHref({ page: "job", id, tab: "overview" });
    player.current?.seek(t);
  };

  if (job.error && !j) return <ErrorNote error={job.error} onRetry={job.reload} />;
  if (!j) return <p className="muted">Loading…</p>;
  const showPlayer = isReady(j.state) && tab !== "cost" && tab !== "delete";

  return (
    <>
      <div className="page-head">
        <div>
          <a href="#/" className="muted small">
            ← Library
          </a>
          <h1 className="truncate">{j.filename}</h1>
          <p className="muted small">
            <code>{j.job_id}</code> · revision {j.revision} · trace <code>{j.trace_id ?? "–"}</code>
          </p>
        </div>
        <StatusBadge state={j.state} />
      </div>
      <nav className="tabs" aria-label="Job sections">
        {TABS.map(([t, label]) => (
          <a key={t} href={routeHref({ page: "job", id, tab: t })} aria-current={tab === t ? "page" : undefined}>
            {label}
          </a>
        ))}
      </nav>
      <div className={showPlayer ? "split" : ""}>
        {showPlayer && (
          <div className="sticky">
            <Player ref={player} jobId={j.job_id} hasCaptions={!!j.captions} onTime={setTime} />
          </div>
        )}
        <div className="stack">
          {tab === "overview" && <Overview j={j} reload={job.reload} />}
          {tab === "captions" && <CaptionsTab job={j} time={time} onSeek={seek} onChanged={job.reload} />}
          {tab === "summary" && <SummaryTab job={j} onSeek={seek} />}
          {tab === "cost" && <CostTab job={j} />}
          {tab === "delete" && <DeleteTab job={j} onDeleted={job.reload} />}
        </div>
      </div>
    </>
  );
}

function Overview({ j, reload }: { j: Job; reload: () => void }) {
  const events = useLoad(() => api.events(j.job_id), [j.job_id, j.revision]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<Error>();
  const acts = actionsFor(j.state);
  const act = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    setError(undefined);
    try {
      await fn();
      reload();
    } catch (e) {
      setError(e as Error);
    } finally {
      setBusy(false);
    }
  };
  const last = j.attempts[j.attempts.length - 1];
  const q = last?.receipts?.quality;

  return (
    <>
      {j.error && (
        <Note tone="bad">
          <strong>{j.error.code}</strong>: {j.error.detail}
        </Note>
      )}
      {j.warnings.map((w) => (
        <Note key={w} tone="warn">
          {w}
        </Note>
      ))}
      {j.state === "FAILED" && j.error?.code?.startsWith("unsupported") && (
        <Note>Retrying runs the same checks on the same file, so it will fail again. Convert the video to H.264 and upload it.</Note>
      )}
      {j.notes.map((n) => (
        <Note key={n}>{n}</Note>
      ))}
      <ErrorNote error={error} />
      <Card
        title="Job"
        actions={
          <>
            {acts.cancel && (
              <button disabled={busy} onClick={() => act(() => api.cancel(j.job_id, j.revision))}>
                ⏹ Cancel
              </button>
            )}
            {acts.retry && (
              <button disabled={busy} className="primary" onClick={() => act(() => api.retry(j.job_id, j.revision))}>
                ↻ Retry
              </button>
            )}
          </>
        }
      >
        <KV
          items={[
            ["Source", <>{formatBytes(j.source.size)} · <Hash value={j.source.sha256} /></>],
            ["Video", j.probe ? `${j.probe.width}×${j.probe.height} ${j.probe.video_codec} · ${formatTime(j.probe.duration_s, false)}` : "–"],
            ["Audio", j.probe ? (j.probe.audio_codec ? `${j.probe.audio_codec} · ${j.probe.audio_channels} ch` : "none") : "–"],
            ["Renditions", j.renditions?.join(" · ") ?? "–"],
            ["Captions", j.captions ? `${reviewLabel(j.captions.review_status)} · revision ${j.captions.revision}` : captionStatus(j.state, j.options.speech, null)],
            ["Published", j.published ? <>attempt {j.published.attempt} · <Hash value={j.published.manifest_hash} /></> : "not yet"],
            ["Created", new Date(j.created_at * 1000).toLocaleString()],
          ]}
        />
      </Card>
      {q && (
        <Card title={<>Quality gate {q.ok ? <span className="badge tone-ok">✓ passed</span> : <span className="badge tone-bad">✕ failed</span>}</>}>
          <table className="table compact">
            <thead>
              <tr>
                <th>Rendition</th>
                <th>SSIM</th>
                <th>PSNR</th>
                <th>Segments</th>
                <th>Keyframe starts</th>
                <th>A/V skew</th>
              </tr>
            </thead>
            <tbody>
              {Object.entries(q.variants ?? {}).map(([name, v]: [string, any]) => (
                <tr key={name}>
                  <td>{name}</td>
                  <td>{v.objective?.ssim?.toFixed(4) ?? "–"}</td>
                  <td>{v.objective?.psnr_db != null ? `${v.objective.psnr_db} dB` : "–"}</td>
                  <td>{v.segments}</td>
                  <td>{v.keyframe_starts}</td>
                  <td>{v.av_start_skew_ms != null ? `${v.av_start_skew_ms} ms` : "no audio"}</td>
                </tr>
              ))}
            </tbody>
          </table>
          <p className="muted small">
            Segment boundaries aligned across renditions: {q.segment_boundaries_aligned ? "yes" : "no"} · gate took {q.seconds}s
          </p>
        </Card>
      )}
      <Card title="Attempts">
        <table className="table compact">
          <thead>
            <tr>
              <th>#</th>
              <th>Worker</th>
              <th>Outcome</th>
              <th>Encode</th>
              <th>Scratch reserved</th>
              <th>Measured cost</th>
            </tr>
          </thead>
          <tbody>
            {j.attempts.map((a) => (
              <tr key={a.n}>
                <td>{a.n}</td>
                <td>{a.worker_id}</td>
                <td>{a.state.toLowerCase()}</td>
                <td>{a.receipts?.encode_seconds != null ? `${a.receipts.encode_seconds}s` : "–"}</td>
                <td>{formatBytes(a.receipts?.scratch?.reserved_bytes)}</td>
                <td>{a.receipts?.measured_usd ? `$${a.receipts.measured_usd}` : "–"}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {j.attempts.length > 1 && <p className="muted small">Only the attempt that holds the current fence can publish; earlier attempts are refused.</p>}
      </Card>
      <Card title="Timeline">
        <ol className="timeline">
          {(events.data?.events ?? []).map((e) => (
            <li key={e.revision} className={`tone-${stateInfo(e.to).tone}`}>
              <span className="dot" aria-hidden="true">
                {stateInfo(e.to).icon}
              </span>
              <div>
                <strong>{stateInfo(e.to).label}</strong>
                <span className="muted small">
                  {" "}
                  · {e.actor} · {relativeTime(e.at)}
                </span>
                {Object.keys(e.detail ?? {}).length > 0 && <div className="muted small">{describeDetail(e.detail)}</div>}
              </div>
            </li>
          ))}
        </ol>
      </Card>
    </>
  );
}
