export class ApiError extends Error {
  constructor(public readonly status: number) { super("API request failed"); }
  get needsLogin() { return this.status === 401 || this.status === 403; }
}

export async function readApi<T>(path: string, signal?: AbortSignal): Promise<T> {
  const timeout = AbortSignal.timeout(10_000);
  const response = await fetch(`/api/v1/${path}`, {
    method: "GET", credentials: "same-origin", cache: "no-store", redirect: "error",
    headers: { Accept: "application/json" },
    signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
  });
  if (response.status === 401 || response.status === 403) throw new ApiError(response.status);
  // A successful login HTML response must never become trading data.
  if (!response.headers.get("content-type")?.includes("application/json")) throw new ApiError(502);
  if (!response.ok) throw new ApiError(response.status);
  return response.json() as Promise<T>;
}
