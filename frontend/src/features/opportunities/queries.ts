import { queryOptions } from "@tanstack/react-query";
import { readApi } from "@/shared/api/client";
import { canPoll } from "@/shared/api/query-client";
import type { components } from "@/shared/api/schema";

export type Opportunity = components["schemas"]["UiOpportunityView"];
export type Opportunities = components["schemas"]["UiOpportunitiesView"];
export const opportunitiesQuery = queryOptions({
  queryKey: ["opportunities", "v1"],
  queryFn: ({ signal }) => readApi<Opportunities>("opportunities", signal),
  enabled: canPoll, refetchInterval: () => canPoll() ? 60_000 : false,
});
