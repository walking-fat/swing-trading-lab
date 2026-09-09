import { Fragment, useState } from "react";
import { ChevronDown, ChevronUp } from "lucide-react";
import { useLanguage } from "@/shared/i18n/context";
import { Button } from "@/shared/ui/button";
import { Badge } from "@/shared/ui/badge";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/shared/ui/table";
import type { Position } from "./queries";

export function money(value: string | null | undefined, language: string) {
  if (value == null) return "—";
  return new Intl.NumberFormat(language === "zh" ? "zh-CN" : "en-US", {
    style: "currency", currency: "USD", maximumFractionDigits: 2,
  }).format(Number(value));
}
export function PositionsTable({ items }: { items: Position[] }) {
  const { t, language } = useLanguage();
  const [expanded, setExpanded] = useState<string | null>(null);
  return <Table>
    <TableHeader><TableRow><TableHead className="pl-6">{t("symbol")}</TableHead>
      <TableHead>{t("quantity")}</TableHead><TableHead>{t("cost")}</TableHead>
      <TableHead>{t("lastPricePnl")}</TableHead><TableHead>{t("strategyState")}</TableHead>
      <TableHead>{t("actualProtection")}</TableHead><TableHead><span className="sr-only">{t("details")}</span></TableHead>
    </TableRow></TableHeader>
    <TableBody>{items.map(item => {
      const open = expanded === item.position_id;
      const phase = item.strategy_phase;
      const phaseText = phase === "INITIAL_PROTECTION" ? t("holding") : phase === "RUNNER" ? t("runner")
        : phase === "FULL_EXIT_PENDING" || phase === "PROTECTIVE_EXIT_PENDING" ? t("exitPending")
        : phase ? t("transitionPending") : t("UNVERIFIED");
      const coverage = { COVERED: t("covered"), PARTIAL: t("partial"), NONE: t("noStop"), UNKNOWN: t("UNVERIFIED"), CONFLICT: t("coverageConflict") };
      return <Fragment key={item.position_id}>
        <TableRow><TableCell className="pl-6 font-semibold tracking-wide">{item.symbol}</TableCell>
          <TableCell className="tabular-nums">{Number(item.quantity).toLocaleString(language)}</TableCell>
          <TableCell className="tabular-nums" title={item.average_entry}>{money(item.average_entry, language)}</TableCell>
          <TableCell><span aria-label={t("priceMissing")}>— / —</span></TableCell>
          <TableCell>{phaseText}</TableCell>
          <TableCell><Badge variant="outline">{coverage[item.protection]}</Badge></TableCell>
          <TableCell className="pr-4"><Button variant="ghost" size="icon" aria-label={`${item.symbol} · ${t("details")}`} aria-expanded={open} aria-controls={`position-${item.position_id}`} onClick={() => setExpanded(open ? null : item.position_id)}>{open ? <ChevronUp /> : <ChevronDown />}</Button></TableCell>
        </TableRow>
        {open && <TableRow id={`position-${item.position_id}`}><TableCell colSpan={7} className="whitespace-normal bg-muted/40 px-6 py-6">
          <div className="grid gap-6 md:grid-cols-2"><div><h3 className="mb-3 font-semibold">{t("exit")}</h3>
            {item.conditions.length === 0 ? <p className="text-muted-foreground">{t("planUnverified")}</p> : <ul className="space-y-2">{item.conditions.map(c => <li key={c.kind} className="flex flex-wrap justify-between gap-2">
              <span>{c.kind === "INITIAL_STOP" ? t("initialStop") : c.kind === "PARTIAL_TAKE_PROFIT" ? t("partialProfit") : c.kind === "TRAILING_STOP" ? t("trailingStop") : t("timeExit")}</span>
              <span className="tabular-nums">{c.price != null ? money(c.price, language) : `${c.holding_day} ${t("holdingDays")} · ${c.trigger_time_et} NY`}{c.quantity != null && ` · ${c.quantity} ${t("shares")}`}{c.filled_quantity != null && ` · ${t("filled")} ${c.filled_quantity}`}{c.state === "COMPLETED" && ` · ${t("completed")}`}</span>
            </li>)}</ul>}
            {item.strategy_version && <p className="mt-4 break-words text-xs text-muted-foreground">{item.strategy_id} / {item.strategy_version}</p>}
            <p className="mt-4 text-xs text-muted-foreground">{t("conditionReference")}</p>
          </div><div><h3 className="mb-3 font-semibold">{t("actualProtection")}</h3>
            <p className="mb-3 text-muted-foreground">{coverage[item.protection]}{item.protected_quantity != null && ` · ${item.protected_quantity} / ${item.quantity} ${t("shares")}`}</p>
            {item.protective_orders.map((order, index) => <p key={index} className="mb-2 tabular-nums">{order.quantity} {t("shares")} · {money(order.stop_price, language)}</p>)}
            <p className="mt-4 text-xs text-muted-foreground">{t("protectionReference")}</p>
          </div></div>
        </TableCell></TableRow>}
      </Fragment>;
    })}</TableBody>
  </Table>;
}
