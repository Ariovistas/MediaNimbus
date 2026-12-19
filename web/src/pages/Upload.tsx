import { useState } from "react";
import { api, type Job } from "../api";
import { checkFile, formatBytes, sha256Hex } from "../lib";
import { Card, ErrorNote, Note } from "../ui";

type Step = "idle" | "hashing" | "session" | "uploading" | "committing" | "done";
const STEPS: [Step, string][] = [["hashing", "Hash the file in your browser"], ["session", "Create the upload session"], ["uploading", "Upload the bytes"], ["committing", "Commit and queue the job"]];

export function Upload() {
  const [file, setFile] = useState<File>();
  const [profile, setProfile] = useState("standard");
  const [speech, setSpeech] = useState(true);
  const [script, setScript] = useState("");
  const [rights, setRights] = useState(false);
  const [step, setStep] = useState<Step>("idle");
  const [error, setError] = useState<Error>();
  const [job, setJob] = useState<Job>();
  const fileProblem = file ? checkFile(file.name, file.size) : null;

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!file || fileProblem || !rights) return;
    setError(undefined);
    try {
      setStep("hashing");
      const buf = await file.arrayBuffer();
      const sha = await sha256Hex(buf);
      setStep("session");
      const options: Record<string, unknown> = { speech, rights_acknowledged: rights };
      if (speech && script.trim()) options.script = script.trim();
      const up = await api.createUpload({ filename: file.name, size: file.size, sha256: sha, profile, options }, `${sha}:${profile}`);
      setStep("uploading");
      const ver = await api.putContent(up.upload_url, buf);
      setStep("committing");
      const j = await api.commit(up.upload_id, ver.version_id);
      setJob(j);
      setStep("done");
    } catch (err) {
      setError(err as Error);
      setStep("idle");
    }
  };
  const busy = step !== "idle" && step !== "done";
  const idx = STEPS.findIndex(([s]) => s === step);

  return (
    <>
      <div className="page-head">
        <div>
          <h1>Upload a video</h1>
          <p className="muted">MP4 or MOV with H.264 video, up to 250 MB, 10 minutes and 1080p.</p>
        </div>
      </div>
      <div className="grid-2">
        <Card title="Source">
          <form onSubmit={submit} className="stack">
            <label className="drop">
              <input type="file" accept="video/mp4,video/quicktime,.mp4,.mov,.m4v" onChange={(e) => setFile(e.target.files?.[0])} disabled={busy} />
              {file ? (
                <span>
                  <strong>{file.name}</strong> · {formatBytes(file.size)}
                </span>
              ) : (
                <span>Choose a video file</span>
              )}
            </label>
            {fileProblem && <Note tone="bad">{fileProblem}</Note>}
            <label>
              Renditions
              <select value={profile} onChange={(e) => setProfile(e.target.value)} disabled={busy}>
                <option value="standard">360p + 720p (720p only when the source is large enough)</option>
                <option value="fixed360">360p only (fastest, cheapest)</option>
              </select>
            </label>
            <label className="check">
              <input type="checkbox" checked={speech} onChange={(e) => setSpeech(e.target.checked)} disabled={busy} /> Make captions
            </label>
            {speech && (
              <label>
                Script (optional)
                <textarea rows={4} value={script} onChange={(e) => setScript(e.target.value)} disabled={busy}
                  placeholder="Paste the narration script to time it against the audio. Without a script, captions need the optional speech engine." />
              </label>
            )}
            <label className="check rights">
              <input type="checkbox" checked={rights} onChange={(e) => setRights(e.target.checked)} disabled={busy} required />
              <span>I have the rights to upload and process this video, and it contains no one's private data without their consent.</span>
            </label>
            <button className="primary" disabled={!file || !!fileProblem || !rights || busy}>
              {busy ? "Working…" : "Upload and process"}
            </button>
          </form>
        </Card>
        <Card title="Progress">
          <ol className="steps">
            {STEPS.map(([s, label], i) => {
              const state = step === "done" || i < idx ? "done" : i === idx ? "now" : "todo";
              return (
                <li key={s} className={state}>
                  <span aria-hidden="true">{state === "done" ? "✓" : state === "now" ? "◑" : "○"}</span> {label}
                </li>
              );
            })}
          </ol>
          <ErrorNote error={error} />
          {job && (
            <Note tone="ok">
              Queued as <a href={`#/jobs/${job.job_id}`}>{job.job_id}</a>. The source is pinned to its SHA-256, so changing the file later
              cannot change this job.
            </Note>
          )}
          <p className="muted small">
            The hash is computed here before upload; the server refuses bytes that do not match it. Repeating the same upload returns the
            same session (idempotency key).
          </p>
        </Card>
      </div>
    </>
  );
}
