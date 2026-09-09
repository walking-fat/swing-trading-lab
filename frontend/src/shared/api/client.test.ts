import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, readApi } from "./client";

afterEach(() => vi.unstubAllGlobals());
describe("read API boundary", () => {
  it("uses only same-origin GET with no caching and passes cancellation", async () => {
    const fetch = vi.fn().mockResolvedValue(new Response('{"items":[]}', { headers: { "content-type": "application/json" } }));
    vi.stubGlobal("fetch", fetch);
    await expect(readApi("guidance", new AbortController().signal)).resolves.toEqual({ items: [] });
    expect(fetch).toHaveBeenCalledWith("/api/v1/guidance", expect.objectContaining({ method: "GET", credentials: "same-origin", cache: "no-store", redirect: "error", signal: expect.any(AbortSignal) }));
  });
  it.each([401, 403])("recognizes access loss even when status %s returns HTML", async status => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("login", { status })));
    try { await readApi("guidance"); expect.fail("must reject"); } catch (error) {
      expect(error).toBeInstanceOf(ApiError);
      expect((error as ApiError).needsLogin).toBe(true);
    }
  });
  it("does not treat a successful HTML login page as data", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("<html>login</html>", { headers: { "content-type": "text/html" } })));
    await expect(readApi("opportunities")).rejects.toMatchObject({ status: 502 });
  });
  it("does not convert unavailable evidence to a successful empty list", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response('{"availability":"UNAVAILABLE","items":[]}', { status: 503, headers: { "content-type": "application/json" } })));
    await expect(readApi("opportunities")).rejects.toMatchObject({ status: 503 });
  });
  it("does not expose raw server errors", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response('{"secret":"connection string"}', { status: 500, headers: { "content-type": "application/json" } })));
    await expect(readApi("opportunities")).rejects.toThrow("API request failed");
  });
});

it("clears cached account data and disables all polling on permission loss", async () => {
  vi.resetModules();
  vi.stubGlobal("window", { dispatchEvent: vi.fn() });
  const { queryClient, canPoll } = await import("./query-client");
  const { ApiError: CurrentApiError } = await import("./client");
  queryClient.setQueryData(["positions"], { account: { equity: "100000" } });
  await expect(queryClient.fetchQuery({ queryKey: ["session"], queryFn: () => Promise.reject(new CurrentApiError(403)) })).rejects.toMatchObject({ status: 403 });
  expect(canPoll()).toBe(false);
  expect(queryClient.getQueryData(["positions"])).toBeUndefined();
  expect(window.dispatchEvent).toHaveBeenCalledOnce();
});
