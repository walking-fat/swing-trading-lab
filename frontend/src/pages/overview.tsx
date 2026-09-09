import { useQuery } from "@tanstack/react-query";
import { ChevronDown } from "lucide-react";
import { useLanguage } from "@/shared/i18n/context";
import { GuidanceSection } from "@/features/guidance/section";
import { OpportunitiesSection } from "@/features/opportunities/section";
import { opportunitiesQuery } from "@/features/opportunities/queries";

import { PositionsSection } from "@/features/positions/section";
import { positionsQuery } from "@/features/positions/queries";
import { money } from "@/features/positions/table";

export function Overview() {
  const { t, language } = useLanguage();
  const holdings = useQuery(positionsQuery);
  const account = !holdings.isError ? holdings.data?.account : null;
  const query = useQuery(opportunitiesQuery);
  return <>
    <div className="page-heading"><h1>{t("overview")}</h1><span className="text-sm text-muted-foreground">{t("readOnly")}</span></div>
    <div className="mb-7 grid grid-cols-1 divide-y rounded-xl border bg-card sm:grid-cols-3 sm:divide-x sm:divide-y-0">
      {[{ name: t("paperEquity"), value: money(account?.equity, language), note: account ? t("accountObservation") : t("UNVERIFIED") }, { name: t("openPositions"), value: !holdings.isError && holdings.data?.total != null ? String(holdings.data.total) : "—", note: t("accountObservation") }, { name: t("candidates"), value: !query.isError && query.data?.total != null ? String(query.data.total) : "—", note: t("research") }].map(stat => <div key={stat.name} className="px-6 py-5">
        <p className="text-sm text-muted-foreground">{stat.name}</p><div className="mt-2 flex items-baseline justify-between gap-3"><span className="text-3xl font-medium tracking-tight tabular-nums">{stat.value}</span><span className="text-xs text-muted-foreground">{stat.note}</span></div>
      </div>)}
    </div>
    <div className="space-y-6">
      <GuidanceSection />
      <PositionsSection />
      <OpportunitiesSection />
      <details className="panel px-6 py-5"><summary className="flex cursor-pointer list-none items-center justify-between font-medium">{t("more")}<ChevronDown size={17} /></summary><p className="mt-4 max-w-3xl text-sm leading-7 text-muted-foreground">{t("moreBody")}</p></details>
    </div>
  </>;
}
