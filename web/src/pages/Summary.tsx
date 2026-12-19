import { useState } from "react";
import { api, type Job } from "../api";
import { formatTime, isReady } from "../lib";
import { Card, Empty, ErrorNote, Note, useLoad } from "../ui";

export function SummaryTab({ job, onSeek }: { job: Job; onSeek: (t: number) => void }) {
  const [engine, setEngine] = useState("extractive");
  const s = useLoad(() => api.summary(job.job_id, engine), [job.job_id, engine, job.captions?.revision]);
  if (!isReady(job.state)) return <Empty>A summary is available once the job is ready.</Empty>;
  return (
    <Card
      title="Summary"
      actions={
        <label className="inline">
          Engine
          <select value={engine} onChange={(e) => setEngine(e.target.value)}>
            <option value="extractive">Extractive (local, no model)</option>
            <option value="ollama">Ollama (local model, optional)</option>
            <option value="openai">OpenAI-compatible (optional)</option>
          </select>
        </label>
      }
    >
      <ErrorNote error={s.error} onRetry={s.reload} />
      {s.data && (
        <>
          {s.data.review_note && <Note tone="warn">Summary {s.data.review_note}.</Note>}
          {s.data.fallback && <Note>{s.data.fallback}</Note>}
          {s.data.claims.length === 0 ? (
            <Empty>No captions to summarise yet.</Empty>
          ) : (
            <ol className="claims">
              {s.data.claims.map((c, i) => (
                <li key={i}>
                  <button className="ghost time" onClick={() => onSeek(c.start)}>
                    ▶ {formatTime(c.start, false)}
                  </button>
                  <span>{c.text}</span>
                  <span className="muted small">cites {c.cue_ids.join(", ")}</span>
                </li>
              ))}
            </ol>
          )}
          <p className="muted small">
            Engine {s.data.engine} · built from caption revision {s.data.captions_revision}. Every claim links to the caption cues it came
            from; press ▶ to check it against the video.
          </p>
        </>
      )}
    </Card>
  );
}
