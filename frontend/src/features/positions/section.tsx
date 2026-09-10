import { useEffect, useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useLocation } from "react-router-dom";
import { ArrowUpRight, TriangleAlert } from "lucide-react";
import { usePositionsStale, positionsQuery } from "./queries";
import { PositionsTable } from "./table";
import { tradingTime } from "@/features/opportunities/opportunity-table";
import { useLanguage } from "@/shared/i18n/context";
import { Button } from "@/shared/ui/button";
import { DataState } from "@/shared/ui/data-state";

export function PositionsSection({ full = false }: { full?: boolean }) {
  const { t, language } = useLanguage();
  const query = useQuery(positionsQuery);
  const [page, setPage] = useState(0);
  const data = query.data;
  const size = full ? 20 : 5;
  const pages = Math.max(1, Math.ceil((data?.items.length ?? 0) / size));
  const current = Math.min(page, pages - 1);
  const stale = usePositionsStale(data);
  const { hash } = useLocation();
  const focusedHash = useRef("");
  useEffect(() => {
    if (!full || !hash.startsWith("#holding-") || focusedHash.current === hash) return;
    const index = data?.items.findIndex(item => `#holding-${item.position_id}` === hash) ?? -1;
    if (index < 0) return;
    const targetPage = Math.floor(index / size);
    if (current !== targetPage) { setPage(targetPage); return; }
    const row = document.getElementById(hash.slice(1));
    if (row) {
      row.scrollIntoView({ block: "center" });
      focusedHash.current = hash;
    }
  }, [full, hash, current, data, size]);
  return <section className="panel overflow-hidden" aria-labelledby="positions-heading">
    <div className="section-heading"><div><h2 id="positions-heading">{t("positions")}</h2><p>{t("positionsNote")}</p></div>
      {!full && !query.isError && (data?.total ?? 0) > 5 && <Button variant="ghost" asChild><Link to="/positions">{t("all")} {data?.total}<ArrowUpRight /></Link></Button>}
    </div>
    {query.isPending ? <DataState loading /> : query.isError || !data || data.availability === "UNAVAILABLE" ? <div className="px-6 pb-7" role="alert"><p className="font-medium">{t("failed")}</p><p className="mt-2 text-sm text-muted-foreground">{t("positionsUnavailable")}</p></div> : <>
      {(data.reconciliation !== "CLEAR" || (data.attention_total ?? 0) > 0) && <div role="status" className="mx-6 mb-5 flex items-start gap-2 rounded-lg border border-amber-600/30 bg-amber-500/5 p-3 text-sm"><TriangleAlert className="mt-1 shrink-0" size={16} /><div>
        {data.reconciliation !== "CLEAR" && <p>{t("reconciliationMismatch")}</p>}
        {(data.attention_total ?? 0) > 0 && <p>{data.attention_total} {t("attentionPositions")}</p>}
      </div></div>}
      {data.items.length === 0 ? <p className="px-6 pb-7 text-muted-foreground">{t(stale ? "staleEmptyPositions" : "emptyPositions")}</p> : <>
        <PositionsTable items={data.items.slice(current * size, current * size + size)} />
        <p className="px-6 py-3 text-xs text-muted-foreground">{t(data.items.some(i => i.current_price != null) ? "brokerMarkNote" : "priceMissing")}</p>
      </>}
      <div className="flex flex-wrap items-center justify-between gap-3 border-t px-6 py-4 text-xs text-muted-foreground">
        <div><p>{t("observedAt")}: {tradingTime(data.observed_at, language)} · NY</p>
          {stale && <p role="status" className="mt-1 font-medium text-amber-700 dark:text-amber-400">{t("stalePositions")}</p>}
        </div><span>{t("paperOnly")}</span>
      </div>
      {full && pages > 1 && <div className="flex items-center justify-end gap-3 border-t px-6 py-3"><Button variant="outline" disabled={current === 0} onClick={() => setPage(current - 1)}>{t("previous")}</Button><span className="text-sm">{current + 1} / {pages}</span><Button variant="outline" disabled={current + 1 === pages} onClick={() => setPage(current + 1)}>{t("next")}</Button></div>}
    </>}
  </section>;
}
