import { useEffect, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { ArrowUpRight } from "lucide-react";
import { opportunitiesQuery } from "./queries";
import { OpportunityTable, tradingTime } from "./opportunity-table";
import { useLanguage } from "@/shared/i18n/context";
import { Button } from "@/shared/ui/button";
import { DataState } from "@/shared/ui/data-state";
import { positionsQuery, usePositionsStale } from "@/features/positions/queries";

export function OpportunitiesSection({ full = false }: { full?: boolean }) {
  const { t, language } = useLanguage();
  const query = useQuery(opportunitiesQuery);
  const holdings = useQuery(positionsQuery);
  const holdingsStale = usePositionsStale(holdings.data);
  const holdingsVerified = !holdings.isError && !holdingsStale && holdings.data?.availability !== "UNAVAILABLE";
  const [page, setPage] = useState(0);
  const [clock, setClock] = useState(Date.now());
  useEffect(() => { const timer = setInterval(() => setClock(Date.now()), 5_000); return () => clearInterval(timer); }, []);
  // Recheck research windows as time advances, even if refreshes fail.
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
    {query.isPending ? <DataState loading /> : query.isError ? <DataState error={query.error} /> : stale || unavailable ? <DataState error={new Error("unverified")} /> : <>
      <div className="px-6 pb-5">
        <dl className="mb-5 grid max-w-sm grid-cols-2 gap-6">
          <div><dt className="text-xs font-medium text-muted-foreground">{t("evaluated")}</dt><dd className="mt-1 text-2xl font-semibold leading-8 tracking-tight tabular-nums">{query.data.evaluated_symbols ?? "—"}</dd></div>
          <div className="border-l pl-6"><dt className="text-xs font-medium text-muted-foreground">{t("qualified")}</dt><dd className="mt-1 text-2xl font-semibold leading-8 tracking-tight tabular-nums">{query.data.total ?? "—"}</dd></div>
        </dl>
        <div className="rounded-lg border bg-muted/50 px-4 py-3">
          <p className="text-xs font-semibold leading-5">{t("priceUnchecked")}</p>
          <ul className="mt-1.5 list-disc space-y-1 pl-4 text-xs leading-5 text-muted-foreground marker:text-muted-foreground/60">
            <li>{t("noPrice")}</li>
            <li>{t("researchWindowNote")}</li>
          </ul>
        </div>
      </div>
      {items.length === 0 ? <DataState /> : <OpportunityTable items={visible} positions={holdings.data?.items ?? []} holdingsVerified={holdingsVerified} />}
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
