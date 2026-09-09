import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ContextSection, SystemAlerts } from "@/features/context/section";
import { useLanguage } from "@/shared/i18n/context";
import { AnalysisSection } from "@/features/reports/section";
import { GuidanceSection } from "@/features/guidance/section";
import { OpportunitiesSection } from "@/features/opportunities/section";
import { opportunitiesQuery } from "@/features/opportunities/queries";

import { PositionsSection } from "@/features/positions/section";
import { positionsAreStale, positionsQuery } from "@/features/positions/queries";
import { money } from "@/features/positions/table";

export function Overview() {
  const { t, language } = useLanguage();
  const [clock, setClock] = useState(Date.now());
  useEffect(() => { const timer = setInterval(() => setClock(Date.now()), 5000); return () => clearInterval(timer); }, []);
  const holdings = useQuery(positionsQuery);
  const account = !holdings.isError ? holdings.data?.account : null;
  const query = useQuery(opportunitiesQuery);
  return <>
    <div className="page-heading"><h1>{t("overview")}</h1><span className="text-sm text-muted-foreground">{t("readOnly")}</span></div>
    <div className="mb-7 grid grid-cols-1 divide-y rounded-xl border bg-card sm:grid-cols-2 lg:grid-cols-4 sm:divide-x sm:divide-y-0">
      {[{ name: t("paperEquity"), value: money(account?.equity, language), note: account ? t("accountObservation") : t("UNVERIFIED") }, { name: t("cash"), value: money(account?.cash, language), note: t("accountObservation") }, { name: t("openPositions"), value: !holdings.isError && holdings.data?.total != null ? String(holdings.data.total) : "—", note: t("accountObservation") }, { name: t("candidates"), value: !query.isError && query.data?.total != null ? String(query.data.total) : "—", note: t("research") }].map(stat => <div key={stat.name} className="px-6 py-5">
        <p className="text-sm text-muted-foreground">{stat.name}</p><div className="mt-2 flex min-w-0 flex-col items-start gap-2"><span className={`max-w-full break-words font-medium tracking-tight tabular-nums ${stat.value.length > 16 ? "text-base" : stat.value.length > 12 ? "text-xl" : "text-3xl"}`}>{stat.value}</span><span className="text-xs text-muted-foreground">{stat.note}</span></div>
      </div>)}
    </div>
    <div className="space-y-6">
      {holdings.data && !holdings.isError && (positionsAreStale(holdings.data, clock) || holdings.data.reconciliation !== "CLEAR" || (holdings.data.attention_total ?? 0) > 0) && <aside className="rounded-xl border border-amber-600/30 bg-amber-500/5 p-5 text-sm" role="alert">
        {positionsAreStale(holdings.data, clock) && <p>{t("stalePositions")}</p>}
        {holdings.data.reconciliation !== "CLEAR" && <p>{t("reconciliationMismatch")}</p>}
        {(holdings.data.attention_total ?? 0) > 0 && <p>{holdings.data.attention_total} {t("attentionPositions")}</p>}
      </aside>}
      <SystemAlerts />
      <GuidanceSection />
      <PositionsSection />
      <OpportunitiesSection />
      <AnalysisSection />
      <ContextSection />
    </div>
  </>;
}
