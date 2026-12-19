import { describe, expect, it } from "vitest";
import {
  actionsFor, activeCue, checkFile, formatBytes, formatTime, formatUsd, isActive, isReady, MAX_BYTES, parseRoute, parseTime,
  relativeTime, routeHref, sha256Hex, stateInfo, STATE_INFO, validateCues, type Cue,
} from "./lib";

describe("state presentation", () => {
  it("gives every state a label, an icon and a tone", () => {
    for (const [state, info] of Object.entries(STATE_INFO)) {
      expect(info.label, state).toBeTruthy();
      expect(info.icon, state).toBeTruthy();
    }
  });
  it("falls back for unknown states without throwing", () => {
    expect(stateInfo("MYSTERY")).toEqual({ label: "MYSTERY", icon: "?", tone: "idle" });
  });
  it("classifies active and ready states", () => {
    expect(isActive("ENCODING")).toBe(true);
    expect(isActive("READY")).toBe(false);
    expect(isReady("READY_WITH_WARNINGS")).toBe(true);
    expect(isReady("FAILED")).toBe(false);
  });
  it("offers only the actions the server accepts", () => {
    expect(actionsFor("QUEUED")).toMatchObject({ cancel: true, retry: false, delete: false });
    expect(actionsFor("PUBLISHING").cancel).toBe(false);
    expect(actionsFor("FAILED")).toMatchObject({ retry: true, delete: true, play: false });
    expect(actionsFor("READY")).toMatchObject({ play: true, editCaptions: true, delete: true, cancel: false });
  });
});

describe("formatting", () => {
  it("formats bytes", () => {
    expect(formatBytes(0)).toBe("0 B");
    expect(formatBytes(1536)).toBe("1.5 KB");
    expect(formatBytes(MAX_BYTES)).toBe("250 MB");
    expect(formatBytes(null)).toBe("–");
  });
  it("round-trips times", () => {
    expect(formatTime(75.25)).toBe("1:15.25");
    expect(parseTime("1:15.25")).toBeCloseTo(75.25);
    expect(parseTime("12.5")).toBe(12.5);
    expect(parseTime("1:02:03")).toBe(3723);
    expect(parseTime("abc")).toBeNull();
    expect(parseTime("1:75")).toBeNull();
  });
  it("formats money from strings without float noise", () => {
    expect(formatUsd("0.003655")).toBe("$0.003655");
    expect(formatUsd("1.00")).toBe("$1.00");
    expect(formatUsd(null)).toBe("–");
  });
  it("describes relative time", () => {
    expect(relativeTime(1000, 1030)).toBe("just now");
    expect(relativeTime(1000, 1000 + 300)).toBe("5 min ago");
    expect(relativeTime(1000, 1000 + 7200)).toBe("2 h ago");
  });
});

describe("caption checks", () => {
  const cue = (id: string, start: number, end: number, text: string): Cue => ({ id, start, end, text });
  it("accepts a clean track", () => {
    expect(validateCues([cue("c1", 0, 2, "Hello there."), cue("c2", 2, 4.5, "Second line.")], 10)).toEqual([]);
  });
  it("finds the problems an editor makes", () => {
    const p = validateCues(
      [cue("c1", 2, 1, "backwards"), cue("c2", 0.5, 3, ""), cue("c3", 3, 3.2, "x".repeat(30)), cue("c4", 3.2, 20, "a\nb\nc")],
      10,
    );
    expect(p.join("\n")).toMatch(/Cue 1: end must be after start/);
    expect(p.join("\n")).toMatch(/Cue 2: text is empty/);
    expect(p.join("\n")).toMatch(/Cue 2: overlaps cue 1/);
    expect(p.join("\n")).toMatch(/Cue 3: \d+ characters per second/);
    expect(p.join("\n")).toMatch(/Cue 4: ends after the video/);
    expect(p.join("\n")).toMatch(/Cue 4: more than 2 lines/);
  });
  it("flags long lines", () => {
    expect(validateCues([cue("c1", 0, 5, "y".repeat(43))]).join()).toMatch(/longer than 42/);
  });
  it("finds the active cue", () => {
    const cues = [cue("a", 0, 2, "a"), cue("b", 2, 4, "b")];
    expect(activeCue(cues, 2)?.id).toBe("b");
    expect(activeCue(cues, 9)).toBeUndefined();
  });
});

describe("upload checks", () => {
  it("checks type and size", () => {
    expect(checkFile("clip.mp4", 10)).toBeNull();
    expect(checkFile("clip.MOV", 10)).toBeNull();
    expect(checkFile("clip.avi", 10)).toMatch(/mp4/);
    expect(checkFile("clip.mp4", 0)).toMatch(/empty/);
    expect(checkFile("clip.mp4", MAX_BYTES + 1)).toMatch(/limit/);
  });
  it("hashes like sha256sum", async () => {
    const data = new TextEncoder().encode("abc").buffer as ArrayBuffer;
    expect(await sha256Hex(data)).toBe("ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
  });
});

describe("routes", () => {
  it("parses hashes", () => {
    expect(parseRoute("")).toEqual({ page: "library" });
    expect(parseRoute("#/upload")).toEqual({ page: "upload" });
    expect(parseRoute("#/jobs/job_abc123")).toEqual({ page: "job", id: "job_abc123", tab: "overview" });
    expect(parseRoute("#/jobs/job_abc123/captions")).toEqual({ page: "job", id: "job_abc123", tab: "captions" });
    expect(parseRoute("#/jobs/job_abc123/nope")).toEqual({ page: "job", id: "job_abc123", tab: "overview" });
    expect(parseRoute("#/jobs/../../etc")).toEqual({ page: "library" });
  });
  it("round-trips", () => {
    for (const h of ["#/", "#/upload", "#/settings", "#/audit", "#/jobs/job_x1", "#/jobs/job_x1/cost"]) {
      expect(routeHref(parseRoute(h))).toBe(h);
    }
  });
});

describe("job presentation helpers", () => {
  it("explains missing captions", async () => {
    const { captionStatus } = await import("./lib");
    expect(captionStatus("READY", true, "reviewed")).toBe("✓ reviewed");
    expect(captionStatus("READY", true, null)).toBe("none found");
    expect(captionStatus("ENCODING", true, null)).toBe("pending");
    expect(captionStatus("FAILED", true, null)).toBe("–");
    expect(captionStatus("READY", false, null)).toBe("off");
  });
  it("shortens event details", async () => {
    const { describeDetail } = await import("./lib");
    const line = describeDetail({ source_sha256: "a".repeat(64), estimate_usd: "0.0018" });
    expect(line).toBe("source sha256: aaaaaaaaaaaa… · estimate usd: 0.0018");
    expect(describeDetail(null)).toBe("");
  });
  it("formats negative money and plurals", async () => {
    const { formatUsd, plural } = await import("./lib");
    expect(formatUsd("-0.003655")).toBe("−$0.003655");
    expect(plural(1, "day")).toBe("1 day");
    expect(plural(7, "day")).toBe("7 days");
  });
});
