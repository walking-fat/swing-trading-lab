import { onlineManager, type QueryClient } from "@tanstack/react-query";
import { canPoll } from "./query-client";

export async function refreshActiveQueries(client: QueryClient) {
  if (!canPoll() || !onlineManager.isOnline()) throw new Error("Refresh unavailable");
  const queries = client.getQueryCache().findAll({ type: "active" });
  const results = await Promise.allSettled(queries.map(query =>
    client.refetchQueries({ predicate: candidate => candidate === query }, { cancelRefetch: false, throwOnError: true }),
  ));
  if (!queries.length || !canPoll() || !onlineManager.isOnline()
    || results.some(result => result.status === "rejected")
    || queries.some(query => query.state.fetchStatus !== "idle" || query.state.status !== "success")) {
    throw new Error("Refresh incomplete");
  }
}
