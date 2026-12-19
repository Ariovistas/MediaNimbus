import { beforeEach, describe, expect, it, vi } from "vitest";

const store = new Map<string, string>();
vi.stubGlobal("sessionStorage", {
  getItem: (k: string) => store.get(k) ?? null,
  setItem: (k: string, v: string) => void store.set(k, v),
  removeItem: (k: string) => void store.delete(k),
});

const { api, ApiError, setToken, getToken } = await import("./api");

function respond(status: number, body: unknown, headers: Record<string, string> = {}) {
  return new Response(typeof body === "string" ? body : JSON.stringify(body), {
    status,
    headers: { "content-type": typeof body === "string" ? "text/plain" : "application/json", ...headers },
  });
}

describe("api client", () => {
  beforeEach(() => store.clear());

  it("sends the bearer token and parses JSON", async () => {
    setToken("mn_test_not_a_secret");
    const fetchMock = vi.fn(async () => respond(200, { owner_id: "own_1", name: "demo", scopes: [], kind: "dev" }));
    vi.stubGlobal("fetch", fetchMock);
    const me = await api.me();
    expect(me.owner_id).toBe("own_1");
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("/v1/me");
    expect(new Headers(init.headers).get("Authorization")).toBe("Bearer mn_test_not_a_secret");
  });

  it("turns Problem JSON into an ApiError with code and trace id", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => respond(412, { title: "captions are at revision 3, not 2", code: "stale_revision", trace_id: "abc123" })));
    const err = await api.saveCaptions("job_x", 2, []).catch((e) => e);
    expect(err).toBeInstanceOf(ApiError);
    expect(err).toMatchObject({ status: 412, code: "stale_revision", traceId: "abc123" });
  });

  it("sends If-Match and Idempotency-Key headers", async () => {
    const fetchMock = vi.fn(async () => respond(200, { revision: 3, cues: [] }));
    vi.stubGlobal("fetch", fetchMock);
    await api.reviewCaptions("job_x", 2);
    await api.createUpload({ filename: "a.mp4" }, "sha:standard");
    const h1 = new Headers((fetchMock.mock.calls[0] as unknown as [string, RequestInit])[1].headers);
    const h2 = new Headers((fetchMock.mock.calls[1] as unknown as [string, RequestInit])[1].headers);
    expect(h1.get("If-Match")).toBe('"2"');
    expect(h2.get("Idempotency-Key")).toBe("sha:standard");
    expect(h2.get("Content-Type")).toBe("application/json");
  });

  it("falls back to the status text and X-Trace-Id for non-JSON errors", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => respond(502, "bad gateway", { "X-Trace-Id": "t-9" })));
    const err = await api.health().catch((e) => e);
    expect(err).toMatchObject({ status: 502, code: "error", traceId: "t-9" });
  });

  it("clears the token", () => {
    setToken("mn_x");
    setToken("");
    expect(getToken()).toBe("");
  });
});
