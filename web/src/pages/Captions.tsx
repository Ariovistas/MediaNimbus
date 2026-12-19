import { useEffect, useMemo, useState } from "react";
import { api, ApiError, getToken, type Job, type Transcript } from "../api";
import { activeCue, formatTime, isReady, parseTime, relativeTime, validateCues, type Cue } from "../lib";
import { Card, Empty, ErrorNote, Hash, Note, useLoad } from "../ui";
import { reviewLabel } from "./Library";

export function CaptionsTab({ job, time, onSeek, onChanged }: { job: Job; time: number; onSeek: (t: number) => void; onChanged: () => void }) {
  const t = useLoad(() => api.transcript(job.job_id), [job.job_id]);
  const revs = useLoad(() => api.revisions(job.job_id), [job.job_id, t.data?.revision]);
  const [draft, setDraft] = useState<Cue[]>([]);
  const [dirty, setDirty] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<Error>();
  const [notes, setNotes] = useState<string[]>([]);

  useEffect(() => {
    if (t.data && !dirty) setDraft(t.data.cues.map((c) => ({ ...c })));
  }, [t.data, dirty]);

  const duration = job.probe?.duration_s as number | undefined;
  const problems = useMemo(() => validateCues(draft, duration), [draft, duration]);
  const current = activeCue(draft, time);

  if (!isReady(job.state)) return <Empty>Captions can be viewed and edited once the job is ready.</Empty>;
  if (t.error) return <ErrorNote error={t.error} onRetry={t.reload} />;
  if (!t.data) return <p className="muted">Loading…</p>;
  const tr: Transcript = t.data;

  const edit = (i: number, patch: Partial<Cue>) => {
    setDraft((d) => d.map((c, k) => (k === i ? { ...c, ...patch } : c)));
    setDirty(true);
  };
  const remove = (i: number) => {
    setDraft((d) => d.filter((_, k) => k !== i));
    setDirty(true);
  };
  const add = () => {
    const last = draft[draft.length - 1];
    const start = last ? last.end : 0;
    setDraft((d) => [...d, { id: `c${String(d.length + 1).padStart(3, "0")}`, start, end: Math.min(start + 2, duration ?? start + 2), text: "" }]);
    setDirty(true);
  };
  const run = async (fn: () => Promise<object>) => {
    setBusy(true);
    setError(undefined);
    try {
      const out = await fn();
      setNotes((out as { notes?: string[] }).notes ?? []);
      setDirty(false);
      await t.reload();
      onChanged();
    } catch (e) {
      setError(e as Error);
    } finally {
      setBusy(false);
    }
  };
  const save = () => run(() => api.saveCaptions(job.job_id, tr.revision, draft));
  const review = () => run(() => api.reviewCaptions(job.job_id, tr.revision));
  const conflict = error instanceof ApiError && error.status === 412;

  return (
    <>
      <Card
        title={<>Captions · revision {tr.revision}</>}
        actions={
          <>
            <button className="ghost" onClick={() => downloadVtt(job.job_id, job.filename).catch((e) => setError(e as Error))}>
              ⇩ WebVTT
            </button>
            <button onClick={add} disabled={busy}>
              + Cue
            </button>
            {tr.review_status !== "reviewed" && !dirty && tr.revision > 0 && (
              <button onClick={review} disabled={busy}>
                ✓ Mark reviewed
              </button>
            )}
            <button className="primary" onClick={save} disabled={busy || !dirty || problems.length > 0}>
              Save revision {tr.revision + 1}
            </button>
          </>
        }
      >
        <p className="muted small">
          {reviewLabel(tr.review_status)} · source {tr.source ?? "none"} · content <Hash value={tr.content_hash} /> · saves send
          <code> If-Match: "{tr.revision}"</code>, so an edit made elsewhere is never overwritten.
        </p>
        {tr.review_status === "machine_generated" && <Note tone="warn">These captions were made by a machine and nobody has checked them yet.</Note>}
        {conflict && (
          <Note tone="warn">
            Someone saved a newer revision while you were editing.{" "}
            <button className="ghost" onClick={() => { setDirty(false); setError(undefined); void t.reload(); }}>
              Load the latest
            </button>
          </Note>
        )}
        {!conflict && <ErrorNote error={error} />}
        {notes.map((n) => (
          <Note key={n}>{n}</Note>
        ))}
        {problems.length > 0 && (
          <Note tone="bad">
            <ul className="plain">
              {problems.slice(0, 6).map((p) => (
                <li key={p}>{p}</li>
              ))}
            </ul>
          </Note>
        )}
        {draft.length === 0 ? (
          <Empty>No captions. Add a cue, or upload again with captions turned on.</Empty>
        ) : (
          <ol className="cues">
            {draft.map((c, i) => (
              <li key={i} className={current === c ? "current" : ""}>
                <button className="ghost time" onClick={() => onSeek(c.start)} title="Play from here">
                  ▶
                </button>
                <TimeInput value={c.start} onChange={(v) => edit(i, { start: v })} label={`Cue ${i + 1} start`} />
                <TimeInput value={c.end} onChange={(v) => edit(i, { end: v })} label={`Cue ${i + 1} end`} />
                <textarea rows={2} value={c.text} onChange={(e) => edit(i, { text: e.target.value })} aria-label={`Cue ${i + 1} text`} />
                <button className="ghost" onClick={() => remove(i)} aria-label={`Remove cue ${i + 1}`}>
                  ✕
                </button>
              </li>
            ))}
          </ol>
        )}
      </Card>
      <Card title="Revision history">
        <table className="table compact">
          <thead>
            <tr>
              <th>Rev</th>
              <th>Source</th>
              <th>By</th>
              <th>Review</th>
              <th>Cues</th>
              <th>Hash</th>
              <th>When</th>
            </tr>
          </thead>
          <tbody>
            {(revs.data?.revisions ?? []).slice().reverse().map((r) => (
              <tr key={r.revision}>
                <td>{r.revision}</td>
                <td>{r.source}</td>
                <td className="small">{r.actor}</td>
                <td className="small">{reviewLabel(r.review_status)}</td>
                <td>{r.cues}</td>
                <td>
                  <Hash value={r.content_hash} n={8} />
                </td>
                <td className="muted small">{relativeTime(r.created_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </Card>
    </>
  );
}

function TimeInput({ value, onChange, label }: { value: number; onChange: (v: number) => void; label: string }) {
  const [text, setText] = useState(formatTime(value));
  useEffect(() => setText(formatTime(value)), [value]);
  return (
    <input
      className={`time-input ${parseTime(text) == null ? "invalid" : ""}`}
      value={text}
      aria-label={label}
      onChange={(e) => setText(e.target.value)}
      onBlur={() => {
        const v = parseTime(text);
        if (v != null) onChange(v);
        else setText(formatTime(value));
      }}
    />
  );
}

/** The VTT route needs the bearer token, so fetch it and save the text instead of linking to it. */
async function downloadVtt(jobId: string, filename: string) {
  const r = await fetch(`/v1/jobs/${jobId}/captions.vtt`, { headers: { Authorization: `Bearer ${getToken()}` } });
  if (!r.ok) throw new ApiError(r.status, "download_failed", "Could not download the captions", r.headers.get("X-Trace-Id") ?? undefined);
  const url = URL.createObjectURL(new Blob([await r.text()], { type: "text/vtt" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = filename.replace(/\.[^.]+$/, "") + ".vtt";
  a.click();
  URL.revokeObjectURL(url);
}
