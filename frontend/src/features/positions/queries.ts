import { queryOptions } from "@tanstack/react-query";
import { readApi } from "@/shared/api/client";
import { canPoll } from "@/shared/api/query-client";
import type { components } from "@/shared/api/schema";

export type Position = components["schemas"]["PositionView"];
export type Positions = components["schemas"]["PositionsView"];
export const positionsQuery = queryOptions({
  queryKey: ["positions", "v1"],
  queryFn: ({ signal }) => readApi<Positions>("positions", signal),
  enabled: canPoll, staleTime: 15_000,
  refetchInterval: () => canPoll() ? 30_000 : false,
});

export function positionsAreStale(data: Positions, now: number) {
  return data.freshness !== "FRESH" || !data.fresh_until || now >= Date.parse(data.fresh_until);
}
