import { afterEach, describe, expect, it, vi } from "vitest";
import { onlineManager, QueryClient, QueryObserver } from "@tanstack/react-query";
import { refreshActiveQueries } from "./refresh";

const access = vi.hoisted(() => ({ allowed: true }));
vi.mock("./query-client", () => ({ canPoll: () => access.allowed }));

const clients: QueryClient[] = [];
const cleanups: (() => void)[] = [];
function setup() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
  clients.push(client);
  return client;
}
function observe(client: QueryClient, key: string, queryFn: () => Promise<unknown>) {
  const observer = new QueryObserver(client, { queryKey: [key], queryFn, initialData: { observed_at: "2026-09-01T00:00:00Z" } });
  cleanups.push(observer.subscribe(() => {}));
}
afterEach(() => {
  cleanups.splice(0).forEach(cleanup => cleanup());
  clients.splice(0).forEach(client => client.clear());
  access.allowed = true;
  onlineManager.setOnline(true);
});

describe("manual refresh", () => {
  it("reloads active data without changing the source timestamp or fetching inactive pages", async () => {
    const client = setup();
    const saved = { observed_at: "2026-09-01T00:00:00Z" };
    const fetch = vi.fn(async () => saved);
    observe(client, "positions", fetch);
    client.setQueryData(["inactive"], saved);
    await refreshActiveQueries(client);
    expect(fetch).toHaveBeenCalledOnce();
    expect(client.getQueryData(["positions"])).toEqual(saved);
    expect(client.getQueryState(["inactive"])?.fetchStatus).toBe("idle");
  });

  it("does not report success or start a request while offline", async () => {
    const client = setup();
    const fetch = vi.fn(async () => ({}));
    observe(client, "positions", fetch);
    onlineManager.setOnline(false);
    await expect(refreshActiveQueries(client)).rejects.toThrow("unavailable");
    expect(fetch).not.toHaveBeenCalled();
  });

  it("waits for the other requests when one fails", async () => {
    const client = setup();
    let finish!: (data: unknown) => void;
    observe(client, "positions", async () => { throw new Error("Server unavailable"); });
    observe(client, "reports", () => new Promise(resolve => { finish = resolve; }));
    let settled = false;
    const result = refreshActiveQueries(client).catch(() => { settled = true; });
    await new Promise(resolve => setTimeout(resolve, 0));
    expect(settled).toBe(false);
    finish({});
    await result;
    expect(settled).toBe(true);
  });

  it("does not report success if access is lost during the request", async () => {
    const client = setup();
    observe(client, "positions", async () => { access.allowed = false; return {}; });
    await expect(refreshActiveQueries(client)).rejects.toThrow("incomplete");
  });
});
