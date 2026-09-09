import { useQuery } from "@tanstack/react-query";
import { BriefcaseBusiness, ChevronDown } from "lucide-react";
import { useLanguage } from "@/shared/i18n/context";
import { GuidanceSection } from "@/features/guidance/section";
import { OpportunitiesSection } from "@/features/opportunities/section";
import { opportunitiesQuery } from "@/features/opportunities/queries";

export function Overview() {
  const { t } = useLanguage();
  const query = useQuery(opportunitiesQuery);
  return <>
    <div className="page-heading"><h1>{t("overview")}</h1><span className="text-sm text-muted-foreground">{t("readOnly")}</span></div>
    <div className="mb-7 grid grid-cols-1 divide-y rounded-xl border bg-card sm:grid-cols-3 sm:divide-x sm:divide-y-0">
      {[{ name: t("paperEquity"), value: "—", note: t("pending") }, { name: t("openPositions"), value: "—", note: t("pending") }, { name: t("candidates"), value: !query.isError && !query.isStale && query.data?.total != null ? String(query.data.total) : "—", note: t("research") }].map(stat => <div key={stat.name} className="px-6 py-5">
        <p className="text-sm text-muted-foreground">{stat.name}</p><div className="mt-2 flex items-baseline justify-between gap-3"><span className="text-3xl font-medium tracking-tight tabular-nums">{stat.value}</span><span className="text-xs text-muted-foreground">{stat.note}</span></div>
      </div>)}
    </div>
    <div className="space-y-6">
      <GuidanceSection />
      <section className="panel"><div className="section-heading"><div><h2>{t("positions")}</h2><p>{t("positionsNote")}</p></div></div>
        <div className="flex items-start gap-4 px-6 pb-7"><BriefcaseBusiness className="mt-1 shrink-0 text-muted-foreground" size={21} /><div><h3 className="font-medium">{t("positionsPending")}</h3><p className="mt-2 text-sm text-muted-foreground">{t("positionsBody")}</p></div></div>
      </section>
      <OpportunitiesSection />
      <details className="panel px-6 py-5"><summary className="flex cursor-pointer list-none items-center justify-between font-medium">{t("more")}<ChevronDown size={17} /></summary><p className="mt-4 max-w-3xl text-sm leading-7 text-muted-foreground">{t("moreBody")}</p></details>
    </div>
  </>;
}
