import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { ArrowUpRight } from "lucide-react";
import { opportunitiesQuery } from "./queries";
import { OpportunityTable, tradingTime } from "./opportunity-table";
import { useLanguage } from "@/shared/i18n/context";
import { Button } from "@/shared/ui/button";
import { Badge } from "@/shared/ui/badge";
import { DataState } from "@/shared/ui/data-state";

export function OpportunitiesSection({ full = false }: { full?: boolean }) {
  const { t, language } = useLanguage();
  const query = useQuery(opportunitiesQuery);
  const [page, setPage] = useState(0);
  const [clock, setClock] = useState(Date.now());
  useEffect(() => { const timer = setInterval(() => setClock(Date.now()), 5_000); return () => clearInterval(timer); }, []);
  // Never keep a previously open window actionable while refreshes fail or time advances.
  const cutoff = query.data?.generated_at ? Date.parse(query.data.generated_at) : 0;
  const stale = !!query.data && Math.max(clock, Date.now()) - cutoff > 90_000;
  const items = query.data?.items ?? [];
  const size = full ? 20 : 5;
  const pageCount = Math.max(1, Math.ceil(items.length / size));
  const currentPage = Math.min(page, pageCount - 1);
  const visible = items.slice(currentPage * size, currentPage * size + size);
  const unavailable = query.data?.availability === "UNAVAILABLE";
  return <section className="panel overflow-hidden" aria-labelledby="opportunity-heading">
    <div className="section-heading">
      <div><h2 id="opportunity-heading">{t("research")}</h2><p>{t("researchNote")}</p></div>
      {!full && !query.isError && !stale && (query.data?.total ?? 0) > 5 && <Button variant="ghost" asChild><Link to="/opportunities">{t("all")} {query.data?.total}<ArrowUpRight /></Link></Button>}
    </div>
    {query.isPending ? <DataState loading /> : query.isError ? <DataState error={query.error} /> : stale || unavailable ? <DataState error={new Error("unverified")} /> : items.length === 0 ? <DataState /> : <>
      <div className="px-6 pb-5"><Badge variant="secondary">{t("priceUnchecked")}</Badge><p className="mt-2 text-sm text-muted-foreground">{t("noPrice")}</p></div>
      <OpportunityTable items={visible} />
      <div className="flex flex-wrap items-center justify-between gap-3 border-t px-6 py-4 text-xs text-muted-foreground">
        <span>{t("checked")}: {tradingTime(query.data?.source_checked_at, language)} · NY</span>
        <span>{t("signalDate")}: {query.data?.signal_session ?? "—"}</span>
      </div>
    </>}
    {full && !query.isError && !stale && pageCount > 1 && <div className="flex items-center justify-end gap-3 border-t px-6 py-3">
      <Button variant="outline" disabled={currentPage === 0} onClick={() => setPage(currentPage - 1)}>{t("previous")}</Button>
      <span className="text-sm tabular-nums">{currentPage + 1} / {pageCount}</span>
      <Button variant="outline" disabled={currentPage + 1 === pageCount} onClick={() => setPage(currentPage + 1)}>{t("next")}</Button>
    </div>}
  </section>;
}
