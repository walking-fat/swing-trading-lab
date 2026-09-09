import { queryOptions } from "@tanstack/react-query";
import { readApi } from "@/shared/api/client";
import { canPoll } from "@/shared/api/query-client";
import type { components } from "@/shared/api/schema";

export const guidanceQuery = queryOptions({
  queryKey: ["guidance", "v1"],
  queryFn: ({ signal }) => readApi<components["schemas"]["UiGuidanceView"]>("guidance", signal),
  enabled: canPoll, staleTime: 300_000, refetchInterval: () => canPoll() ? 300_000 : false,
});
