import { useState } from "react";
import { api } from "../api";
import { formatBytes, formatUsd, plural } from "../lib";
import { Card, ErrorNote, KV, Note, useLoad } from "../ui";
import { Stat } from "./Cost";

const days = (s: number) => plural(Math.round(s / 86400), "day");

export function Settings() {
  const s = useLoad(() => api.settings(), []);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<Error>();
  if (s.error && !s.data) return <ErrorNote error={s.error} onRetry={s.reload} />;
  if (!s.data) return <p className="muted">Loading…</p>;
  const d = s.data;
  const toggle = async () => {
    setBusy(true);
    setError(undefined);
    try {
      await api.setAdmission(!d.admission_enabled);
      await s.reload();
    } catch (e) {
      setError(e as Error);
    } finally {
      setBusy(false);
    }
  };
  const used = Number(d.budget.reserved) + Number(d.budget.measured);
  const pct = Math.min(100, (used / Math.max(Number(d.budget.cap), 1e-9)) * 100);
  return (
    <>
      <div className="page-head">
        <div>
          <h1>Cost &amp; settings</h1>
          <p className="muted">
            Profile <strong>{d.profile}</strong> · source storage {d.storage.source_backend}
            {d.storage.bucket ? ` (${d.storage.bucket})` : ""}
          </p>
        </div>
      </div>
      <div className="stats">
        <Stat label="Budget cap" value={formatUsd(d.budget.cap)} />
        <Stat label="Reserved + measured" value={formatUsd(used)} />
        <Stat label="Jobs admitted" value={`${d.budget.admitted_jobs} / ${d.budget.max_jobs}`} />
      </div>
      <div className="meter" role="meter" aria-valuenow={Math.round(pct)} aria-valuemin={0} aria-valuemax={100} aria-label="Budget used">
        <span style={{ width: `${pct}%` }} />
      </div>
      <Card
        title="Admission"
        actions={
          <button className={d.admission_enabled ? "danger" : "primary"} disabled={busy} onClick={toggle}>
            {d.admission_enabled ? "⏸ Stop admitting jobs" : "▶ Resume admission"}
          </button>
        }
      >
        {d.admission_enabled ? (
          <Note tone="ok">New jobs are admitted while they fit the budget.</Note>
        ) : (
          <Note tone="warn">The kill switch is on: new uploads are refused; running jobs finish.</Note>
        )}
        <ErrorNote error={error} />
      </Card>
      <div className="grid-2">
        <Card title="Rate card">
          <KV
            items={[
              ["Name", d.rate_card.name],
              ["Region", d.rate_card.region],
              ["As of", `${d.rate_card.as_of} (valid until ${d.rate_card.valid_until})`],
              ["Available", d.rate_cards_available.join(", ")],
            ]}
          />
          <p className="muted small">{d.rate_card.note}</p>
        </Card>
        <Card title="Limits">
          <KV
            items={[
              ["Largest upload", formatBytes(d.limits.max_bytes)],
              ["Uploads per minute", String(d.limits.uploads_per_minute)],
              ["Concurrent jobs", String(d.limits.max_concurrent)],
              ["Attempts per job", String(d.limits.max_attempts)],
              ["Scratch per job", formatBytes(d.limits.scratch_limit_bytes)],
            ]}
          />
        </Card>
        <Card title="Quality gate">
          <KV
            items={[
              ["Enabled", d.quality.enabled ? "yes" : "no"],
              ["Fail below SSIM", String(d.quality.min_ssim)],
              ["Warn below SSIM", String(d.quality.warn_ssim)],
              ["Max A/V skew", `${d.quality.max_av_skew_ms} ms`],
            ]}
          />
        </Card>
        <Card title="Retention and identity">
          <KV
            items={[
              ["Published outputs", days(d.retention_seconds.outputs)],
              ["Staging", days(d.retention_seconds.staging)],
              ["Audit records", days(d.retention_seconds.audit)],
              ["Token issuer", d.identity.issuer],
              ["Dev tokens", d.identity.dev_identity ? "allowed (local profile)" : "refused"],
              ["Speech engine", d.speech.whisper_installed ? "faster-whisper" : "script alignment only"],
            ]}
          />
        </Card>
      </div>
    </>
  );
}
