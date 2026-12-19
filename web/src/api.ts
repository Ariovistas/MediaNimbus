// Typed client for the MediaNimbus HTTP API. Errors carry the Problem JSON code and trace id.
import type { Cue } from "./lib";

export class ApiError extends Error {
  constructor(public status: number, public code: string, message: string, public traceId?: string) {
    super(message);
  }
}

const TOKEN_KEY = "mn_token";
export const getToken = () => sessionStorage.getItem(TOKEN_KEY) ?? "";
export const setToken = (t: string) => (t ? sessionStorage.setItem(TOKEN_KEY, t) : sessionStorage.removeItem(TOKEN_KEY));

/** `#token=...` from `medianimbus serve` is moved into sessionStorage and removed from the address bar. */
export function adoptTokenFromHash(): void {
  const m = location.hash.match(/^#token=([^&]+)/);
  if (m) {
    setToken(decodeURIComponent(m[1]));
    history.replaceState(null, "", location.pathname + "#/");
  }
}

async function call<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  const token = getToken();
  if (token) headers.set("Authorization", `Bearer ${token}`);
  if (init.body && typeof init.body === "string" && !headers.has("Content-Type")) headers.set("Content-Type", "application/json");
  const r = await fetch(path, { ...init, headers });
  const type = r.headers.get("content-type") ?? "";
  const body = type.includes("json") ? await r.json() : await r.text();
  if (!r.ok) {
    const p = typeof body === "object" && body ? body : {};
    throw new ApiError(r.status, p.code ?? "error", p.title ?? r.statusText, p.trace_id ?? r.headers.get("X-Trace-Id") ?? undefined);
  }
  return body as T;
}

export interface Attempt {
  n: number;
  worker_id: string;
  state: string;
  started_at: number;
  ended_at: number | null;
  receipts: Record<string, any>;
}

export interface Job {
  job_id: string;
  filename: string;
  state: string;
  revision: number;
  attempt: number;
  profile: string;
  source: { sha256: string; version_id: string; size: number };
  probe: Record<string, any> | null;
  renditions: string[] | null;
  notes: string[];
  warnings: string[];
  error: { code: string; detail: string } | null;
  published: { manifest_hash: string; attempt: number; at: number } | null;
  attempts: Attempt[];
  options: { speech: boolean; script: boolean; rights_acknowledged: boolean };
  captions: { revision: number; source: string; review_status: string } | null;
  trace_id: string | null;
  created_at: number;
  updated_at: number;
}

export interface JobEvent {
  revision: number;
  at: number;
  actor: string;
  from: string | null;
  to: string;
  detail: Record<string, any>;
}

export interface Transcript {
  job_id: string;
  revision: number;
  source: string | null;
  review_status: string | null;
  content_hash?: string;
  cues: Cue[];
}

export interface Claim {
  text: string;
  cue_ids: string[];
  start: number;
  end: number;
}

export interface Summary {
  engine: string;
  claims: Claim[];
  captions_revision: number;
  captions_review_status: string | null;
  review_note?: string | null;
  fallback?: string;
}

export interface LedgerEntry {
  kind: string;
  amount: string;
  at: number;
  note: string;
  rate_card_hash: string;
}

export interface CostView {
  currency: string;
  rate_card: { name: string; region: string; as_of: string; valid_until: string; hash: string; note: string; problem: string | null };
  estimated: Record<string, any> | null;
  reserved: string;
  measured: string;
  actual: string | null;
  actual_note: string;
  ledger: LedgerEntry[];
  budget: Record<string, string>;
}

export interface Inventory {
  job_id: string;
  state: string;
  can_delete_now: boolean;
  blocked_reason: string | null;
  removes: { objects: { prefix: string; objects: number; bytes: number; store: string }[]; captions: number; artifacts: number;
    playback_grants: string; published_pointer: boolean };
  keeps: Record<string, string | number>;
}

export interface Revision {
  revision: number;
  source: string;
  actor: string;
  review_status: string;
  content_hash: string;
  cues: number;
  created_at: number;
}

export interface AuditRecord {
  at: number;
  trace_id: string | null;
  actor: string;
  action: string;
  target: string;
  result: string;
  reason: string | null;
}

const json = (b: unknown) => JSON.stringify(b);
const ifMatch = (rev: number) => ({ "If-Match": `"${rev}"` });

export const api = {
  health: () => call<{ ok: boolean; version: string; profile: string }>("/healthz"),
  me: () => call<{ owner_id: string; name: string; scopes: string[]; kind: string }>("/v1/me"),
  jobs: (status?: string) => call<{ jobs: Job[]; next_cursor: string | null }>(`/v1/jobs?limit=100${status ? `&status=${encodeURIComponent(status)}` : ""}`),
  job: (id: string) => call<Job>(`/v1/jobs/${id}`),
  events: (id: string) => call<{ events: JobEvent[] }>(`/v1/jobs/${id}/events`),
  createUpload: (body: object, idempotencyKey: string) =>
    call<{ upload_id: string; upload_url: string }>("/v1/uploads", { method: "POST", body: json(body), headers: { "Idempotency-Key": idempotencyKey } }),
  putContent: (url: string, data: ArrayBuffer) => call<{ version_id: string; sha256: string }>(url, { method: "PUT", body: data }),
  commit: (uploadId: string, versionId: string) =>
    call<Job>(`/v1/uploads/${uploadId}/commit`, { method: "POST", body: json({ version_id: versionId }) }),
  cancel: (id: string, rev: number) => call<Job>(`/v1/jobs/${id}/cancel`, { method: "POST", body: json({ expected_revision: rev }) }),
  retry: (id: string, rev: number) => call<Job>(`/v1/jobs/${id}/retry`, { method: "POST", body: json({ expected_revision: rev }) }),
  inventory: (id: string) => call<Inventory>(`/v1/jobs/${id}/delete-inventory`),
  remove: (id: string) => call<{ state: string; receipt: any }>(`/v1/jobs/${id}`, { method: "DELETE" }),
  playback: (id: string) => call<{ manifest_url: string; poster_url: string; captions_url: string; expires_at: number }>(`/v1/jobs/${id}/playback`, { method: "POST" }),
  transcript: (id: string) => call<Transcript>(`/v1/jobs/${id}/transcript`),
  saveCaptions: (id: string, rev: number, cues: Cue[]) =>
    call<Transcript & { notes: string[] }>(`/v1/jobs/${id}/captions`, { method: "PUT", body: json({ cues }), headers: ifMatch(rev) }),
  reviewCaptions: (id: string, rev: number) => call<Transcript>(`/v1/jobs/${id}/captions/review`, { method: "POST", headers: ifMatch(rev) }),
  revisions: (id: string) => call<{ revisions: Revision[] }>(`/v1/jobs/${id}/captions/revisions`),
  summary: (id: string, engine = "extractive") => call<Summary>(`/v1/jobs/${id}/summary?engine=${engine}`),
  cost: (id: string) => call<CostView>(`/v1/jobs/${id}/cost`),
  settings: () => call<Record<string, any>>("/v1/settings"),
  setAdmission: (enabled: boolean) => call<{ admission_enabled: boolean }>("/v1/settings/admission", { method: "PUT", body: json({ enabled }) }),
  audit: () => call<{ records: AuditRecord[] }>("/v1/audit?limit=200"),
};
