import { useQuery } from "@tanstack/react-query";
import { ContextSection, SystemAlerts } from "@/features/context/section";
import { useLanguage } from "@/shared/i18n/context";
import { AnalysisSection } from "@/features/reports/section";
import { OpportunitiesSection } from "@/features/opportunities/section";
import { opportunitiesQuery } from "@/features/opportunities/queries";

import { PositionsSection } from "@/features/positions/section";
import { positionsQuery, usePositionsStale } from "@/features/positions/queries";
import { money } from "@/features/positions/table";
import { PageHeading } from "@/shared/ui/page-heading";

export function Overview() {
  const { t, language } = useLanguage();
  const holdings = useQuery(positionsQuery);
  const stale = usePositionsStale(holdings.data);
  const current = !holdings.isError && holdings.data?.availability !== "UNAVAILABLE" && !stale;
  const account = current ? holdings.data?.account : null;
  const accountNote = current ? t("accountObservation") : t("currentAccountUnknown");
  const query = useQuery(opportunitiesQuery);
  return <>
    <PageHeading title={t("overview")} />
    <div className="mb-7 grid grid-cols-1 divide-y rounded-xl border bg-card sm:grid-cols-2 lg:grid-cols-4 sm:divide-x sm:divide-y-0">
      {[{ name: t("paperEquity"), value: money(account?.equity, language), note: accountNote }, { name: t("cash"), value: money(account?.cash, language), note: accountNote }, { name: t("openPositions"), value: current && holdings.data?.total != null ? String(holdings.data.total) : "—", note: accountNote }, { name: t("candidates"), value: !query.isError && query.data?.total != null ? String(query.data.total) : "—", note: t("research") }].map(stat => <div key={stat.name} className="px-6 py-5">
        <p className="text-sm text-muted-foreground">{stat.name}</p><div className="mt-2 flex min-w-0 flex-col items-start gap-2"><span className={`max-w-full break-words font-semibold tracking-tight tabular-nums ${stat.value.length > 16 ? "text-base" : stat.value.length > 12 ? "text-xl" : "text-3xl"}`}>{stat.value}</span><span className="text-xs text-muted-foreground">{stat.note}</span></div>
      </div>)}
    </div>
    <div className="space-y-6">
      <SystemAlerts />
      <PositionsSection />
      <OpportunitiesSection />
      <AnalysisSection />
      <ContextSection />
    </div>
  </>;
}
