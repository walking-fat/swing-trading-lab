import { queryOptions } from "@tanstack/react-query";
import { readApi } from "@/shared/api/client";
import { canPoll } from "@/shared/api/query-client";
import type { components } from "@/shared/api/schema";

export type Report = components["schemas"]["ReportView"];
export type Reports = components["schemas"]["ReportsView"];
export const latestAnalysisQuery = queryOptions({
  queryKey: ["analyses", "latest"],
  queryFn: ({ signal }) => readApi<Reports>("analyses/latest", signal),
  enabled: canPoll, staleTime: 300_000,
  refetchInterval: () => canPoll() ? 300_000 : false,
});
