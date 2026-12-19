import { useState } from "react";
import { api, type Job } from "../api";
import { formatBytes } from "../lib";
import { Card, ErrorNote, KV, Note, useLoad } from "../ui";

export function DeleteTab({ job, onDeleted }: { job: Job; onDeleted: () => void }) {
  const inv = useLoad(() => api.inventory(job.job_id), [job.job_id, job.revision]);
  const [confirm, setConfirm] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<Error>();
  const [receipt, setReceipt] = useState<any>();

  if (job.state === "DELETED") return <Note tone="ok">This job was deleted. Only its tombstone and audit records remain.</Note>;
  if (inv.error) return <ErrorNote error={inv.error} onRetry={inv.reload} />;
  if (!inv.data) return <p className="muted">Loading…</p>;
  const d = inv.data;
  const totalBytes = d.removes.objects.reduce((s, o) => s + o.bytes, 0);
  const totalObjects = d.removes.objects.reduce((s, o) => s + o.objects, 0);
  const doDelete = async () => {
    setBusy(true);
    setError(undefined);
    try {
      const r = await api.remove(job.job_id);
      setReceipt(r.receipt);
      onDeleted();
    } catch (e) {
      setError(e as Error);
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <Card title="What deleting removes">
        <table className="table compact">
          <thead>
            <tr>
              <th>Location</th>
              <th>Store</th>
              <th>Objects</th>
              <th>Size</th>
            </tr>
          </thead>
          <tbody>
            {d.removes.objects.map((o) => (
              <tr key={o.prefix}>
                <td className="mono small">{o.prefix}/</td>
                <td>{o.store}</td>
                <td>{o.objects}</td>
                <td>{formatBytes(o.bytes)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        <KV
          items={[
            ["Total", `${totalObjects} objects · ${formatBytes(totalBytes)}`],
            ["Caption revisions", String(d.removes.captions)],
            ["Playback links", d.removes.playback_grants],
            ["Published pointer", d.removes.published_pointer ? "removed" : "none"],
          ]}
        />
      </Card>
      <Card title="What is kept">
        <KV items={Object.entries(d.keeps).filter(([k]) => k !== "why").map(([k, v]) => [k.replace(/_/g, " "), String(v)])} />
        <p className="muted small">{String(d.keeps.why ?? "")}</p>
      </Card>
      <Card title="Delete this job" className="danger-zone">
        {!d.can_delete_now ? (
          <Note tone="warn">{d.blocked_reason}</Note>
        ) : receipt ? (
          <Note tone="ok">
            Deleted. Removed {Object.values(receipt.prefixes ?? {}).reduce((n: number, p: any) => n + (p.files_removed ?? 0), 0)} files; storage verified empty: {receipt.verified_empty ? "yes" : "no"}.
          </Note>
        ) : (
          <div className="stack">
            <label>
              Type the file name to confirm: <code>{job.filename}</code>
              <input value={confirm} onChange={(e) => setConfirm(e.target.value)} aria-label="Confirm file name" />
            </label>
            <button className="danger" disabled={busy || confirm !== job.filename} onClick={doDelete}>
              ⌫ Delete permanently
            </button>
            <p className="muted small">This cannot be undone. Repeating the request returns the same receipt.</p>
          </div>
        )}
        <ErrorNote error={error} />
      </Card>
    </>
  );
}
