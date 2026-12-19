// Pure helpers shared by the pages. Kept free of React and the DOM so vitest can test them in node.

export type JobState =
  | "COMMITTED" | "QUEUED" | "PROBING" | "ENCODING" | "VALIDATING" | "ENRICHING" | "PUBLISHING"
  | "READY" | "READY_WITH_WARNINGS" | "FAILED" | "CANCEL_REQUESTED" | "CANCELED" | "DELETE_PENDING" | "DELETED";

export type Tone = "ok" | "warn" | "bad" | "busy" | "idle";

// Status is always text + icon, never color alone (plan: UI design rules).
export const STATE_INFO: Record<JobState, { label: string; icon: string; tone: Tone }> = {
  COMMITTED: { label: "Committed", icon: "●", tone: "idle" },
  QUEUED: { label: "Queued", icon: "◷", tone: "idle" },
  PROBING: { label: "Probing", icon: "◔", tone: "busy" },
  ENCODING: { label: "Encoding", icon: "◑", tone: "busy" },
  VALIDATING: { label: "Validating", icon: "◕", tone: "busy" },
  ENRICHING: { label: "Captioning", icon: "◕", tone: "busy" },
  PUBLISHING: { label: "Publishing", icon: "⇪", tone: "busy" },
  READY: { label: "Ready", icon: "✓", tone: "ok" },
  READY_WITH_WARNINGS: { label: "Ready with warnings", icon: "⚠", tone: "warn" },
  FAILED: { label: "Failed", icon: "✕", tone: "bad" },
  CANCEL_REQUESTED: { label: "Cancelling", icon: "⏹", tone: "busy" },
  CANCELED: { label: "Cancelled", icon: "⏹", tone: "idle" },
  DELETE_PENDING: { label: "Deleting", icon: "⌫", tone: "busy" },
  DELETED: { label: "Deleted", icon: "⌫", tone: "idle" },
};

export function stateInfo(state: string) {
  return STATE_INFO[state as JobState] ?? { label: state, icon: "?", tone: "idle" as Tone };
}

const PROCESSING: JobState[] = ["PROBING", "ENCODING", "VALIDATING", "ENRICHING", "PUBLISHING"];
export const isActive = (s: string) => s === "QUEUED" || s === "COMMITTED" || s === "CANCEL_REQUESTED" || PROCESSING.includes(s as JobState);
export const isReady = (s: string) => s === "READY" || s === "READY_WITH_WARNINGS";

/** Which owner actions the server will accept in this state (mirrors domain/states.py). */
export function actionsFor(state: string) {
  return {
    cancel: state === "QUEUED" || (PROCESSING.includes(state as JobState) && state !== "PUBLISHING"),
    retry: state === "FAILED" || state === "CANCELED",
    delete: ["READY", "READY_WITH_WARNINGS", "FAILED", "CANCELED", "DELETE_PENDING"].includes(state),
    play: isReady(state),
    editCaptions: isReady(state),
  };
}

export function formatBytes(n: number | null | undefined): string {
  if (n == null || !Number.isFinite(n)) return "–";
  const units = ["B", "KB", "MB", "GB"];
  let i = 0;
  let v = n;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i++;
  }
  return `${i === 0 ? v : Number(v.toFixed(1))} ${units[i]}`;
}

/** Seconds as m:ss.cc (cue times, centiseconds) or h:mm:ss for long media. */
export function formatTime(t: number, precise = true): string {
  if (!Number.isFinite(t) || t < 0) return "–";
  const h = Math.floor(t / 3600);
  const m = Math.floor((t % 3600) / 60);
  const s = t % 60;
  const ss = precise ? s.toFixed(2).padStart(5, "0") : String(Math.floor(s)).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${ss}` : `${m}:${ss}`;
}

export function parseTime(text: string): number | null {
  const raw = text.trim();
  if (!raw || raw.split(":").length > 3) return null;
  const parts = raw.split(":").map((p) => (p.trim() === "" ? NaN : Number(p)));
  if (parts.some((p) => !Number.isFinite(p) || p < 0)) return null;
  if (parts.slice(1).some((p) => p >= 60)) return null;
  return parts.reduce((acc, p) => acc * 60 + p, 0);
}

export function formatUsd(v: string | number | null | undefined): string {
  if (v == null || v === "") return "–";
  const n = typeof v === "number" ? v : Number(v);
  if (!Number.isFinite(n)) return String(v);
  const sign = n < 0 ? "−" : "";
  const a = Math.abs(n);
  return `${sign}$${a !== 0 && a < 0.01 ? a.toFixed(6) : a.toFixed(2)}`;
}

/** Captions column text for a job: what exists, or why nothing does. */
export function captionStatus(state: string, speechRequested: boolean, reviewStatus: string | null | undefined): string {
  if (reviewStatus) return ({ machine_generated: "◌ machine, unreviewed", owner_edited: "✎ edited", reviewed: "✓ reviewed" } as Record<string, string>)[reviewStatus] ?? reviewStatus;
  if (!speechRequested) return "off";
  if (isReady(state)) return "none found";
  return isActive(state) ? "pending" : "–";
}

/** One line for an event's detail: short values, hashes cut to 12 characters. */
export function describeDetail(detail: Record<string, unknown> | null | undefined): string {
  return Object.entries(detail ?? {})
    .map(([k, v]) => {
      let text = typeof v === "string" ? v : JSON.stringify(v);
      if (/^(sha256:)?[0-9a-f]{40,}$/.test(text)) text = text.replace(/^sha256:/, "").slice(0, 12) + "…";
      if (text.length > 80) text = text.slice(0, 77) + "…";
      return `${k.replace(/_/g, " ")}: ${text}`;
    })
    .join(" · ");
}

export function plural(n: number, word: string): string {
  return `${n} ${word}${n === 1 ? "" : "s"}`;
}

export function relativeTime(epochSeconds: number, now = Date.now() / 1000): string {
  const d = Math.max(0, now - epochSeconds);
  if (d < 45) return "just now";
  if (d < 90) return "1 min ago";
  if (d < 3600) return `${Math.round(d / 60)} min ago`;
  if (d < 86400) return `${Math.round(d / 3600)} h ago`;
  return `${Math.round(d / 86400)} d ago`;
}

export interface Cue {
  id: string;
  start: number;
  end: number;
  text: string;
}

export const MAX_LINE = 42;
export const MAX_LINES = 2;
export const MAX_CPS = 20;

/** Client-side checks before a caption save; the server normalises again and is the authority. */
export function validateCues(cues: Cue[], duration?: number): string[] {
  const problems: string[] = [];
  cues.forEach((c, i) => {
    const n = i + 1;
    if (!(c.end > c.start)) problems.push(`Cue ${n}: end must be after start`);
    if (duration != null && c.end > duration + 0.5) problems.push(`Cue ${n}: ends after the video (${formatTime(duration)})`);
    if (!c.text.trim()) problems.push(`Cue ${n}: text is empty`);
    const lines = c.text.split("\n");
    if (lines.length > MAX_LINES) problems.push(`Cue ${n}: more than ${MAX_LINES} lines`);
    if (lines.some((l) => l.length > MAX_LINE)) problems.push(`Cue ${n}: a line is longer than ${MAX_LINE} characters`);
    const cps = c.text.replace(/\n/g, " ").length / Math.max(c.end - c.start, 0.001);
    if (c.end > c.start && cps > MAX_CPS) problems.push(`Cue ${n}: ${cps.toFixed(0)} characters per second is hard to read`);
    if (i > 0 && c.start < cues[i - 1].end - 1e-6) problems.push(`Cue ${n}: overlaps cue ${n - 1}`);
  });
  return problems;
}

export function activeCue(cues: Cue[], t: number): Cue | undefined {
  return cues.find((c) => t >= c.start && t < c.end);
}

export async function sha256Hex(data: ArrayBuffer): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", data);
  return Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, "0")).join("");
}

export const ACCEPTED = /\.(mp4|mov|m4v)$/i;
export const MAX_BYTES = 250 * 1024 * 1024;

export function checkFile(name: string, size: number): string | null {
  if (!ACCEPTED.test(name)) return "Choose an .mp4, .mov or .m4v file.";
  if (size <= 0) return "That file is empty.";
  if (size > MAX_BYTES) return `That file is ${formatBytes(size)}; the limit is ${formatBytes(MAX_BYTES)}.`;
  return null;
}

export type Route =
  | { page: "library" }
  | { page: "upload" }
  | { page: "job"; id: string; tab: "overview" | "captions" | "summary" | "cost" | "delete" }
  | { page: "settings" }
  | { page: "audit" };

const TABS = ["overview", "captions", "summary", "cost", "delete"] as const;

export function parseRoute(hash: string): Route {
  const parts = hash.replace(/^#\/?/, "").split("/").filter(Boolean);
  if (parts[0] === "upload") return { page: "upload" };
  if (parts[0] === "settings") return { page: "settings" };
  if (parts[0] === "audit") return { page: "audit" };
  if (parts[0] === "jobs" && parts[1] && /^job_[A-Za-z0-9]+$/.test(parts[1])) {
    const tab = (TABS as readonly string[]).includes(parts[2]) ? (parts[2] as (typeof TABS)[number]) : "overview";
    return { page: "job", id: parts[1], tab };
  }
  return { page: "library" };
}

export function routeHref(r: Route): string {
  if (r.page === "job") return `#/jobs/${r.id}${r.tab === "overview" ? "" : "/" + r.tab}`;
  return r.page === "library" ? "#/" : `#/${r.page}`;
}
