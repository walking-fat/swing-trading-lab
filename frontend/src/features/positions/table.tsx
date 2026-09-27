import { Fragment, useState } from "react";
import { ChevronDown, ChevronUp } from "lucide-react";
import { useLanguage } from "@/shared/i18n/context";
import { Button } from "@/shared/ui/button";
import { Badge } from "@/shared/ui/badge";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/shared/ui/table";
import type { Position } from "./queries";
import { timeExitLabel } from "./exit-label";

export function money(value: string | null | undefined, language: string) {
  if (value == null) return "—";
  return new Intl.NumberFormat(language === "zh" ? "zh-CN" : "en-US", {
    style: "currency", currency: "USD", maximumFractionDigits: 2,
  }).format(Number(value));
}
export function PricePosition({ item }: { item: Position }) {
  const { t, language } = useLanguage();
  if (item.current_price == null) return null;
  const points = [
    { label: t("cost"), value: item.average_entry },
    ...item.conditions.filter(c => c.price != null && c.state !== "COMPLETED" &&
      (c.kind !== "INITIAL_STOP" || item.strategy_phase !== "RUNNER"))
      .map(c => ({ label: c.kind === "PARTIAL_TAKE_PROFIT" ? t("partialProfit") : t("stop"), value: c.price! })),
    { label: t("brokerMark"), value: item.current_price },
  ];
  const values = points.map(p => Number(p.value));
  const low = Math.min(...values), high = Math.max(...values);
  const padding = Math.max((high - low) * .12, high * .01, .01);
  const x = (value: string) => 10 + (Number(value) - low + padding) / (high - low + 2 * padding) * 80;
  return <figure className="mt-5 rounded-lg border bg-background p-4">
    <figcaption className="text-xs text-muted-foreground">{t("pricePosition")}</figcaption>
    <svg viewBox="0 0 100 12" className="my-2 w-full" role="img" aria-label={points.map(p => `${p.label} ${money(p.value, language)}`).join(", ")}>
      <line x1="10" y1="6" x2="90" y2="6" stroke="currentColor" opacity=".2" strokeWidth=".5" />
      {points.map((p, i) => <circle key={i} cx={x(p.value)} cy="6" r={i === points.length - 1 ? 1.6 : 1} fill="currentColor" opacity={i === points.length - 1 ? 1 : .4} />)}
    </svg>
    <div className="flex flex-wrap gap-x-5 gap-y-2 text-xs">{points.map((p, i) => <span key={i}>{p.label} · {money(p.value, language)}</span>)}</div>
    <p className="mt-3 text-xs text-muted-foreground">{t("brokerMarkNote")}</p>
  </figure>;
}

export function PositionsTable({ items }: { items: Position[] }) {
  const { t, language } = useLanguage();
  const [expanded, setExpanded] = useState<string | null>(null);
  return <Table className="responsive-table">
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
        <TableRow id={`holding-${item.position_id}`} className="scroll-mt-4 target:bg-accent"><TableCell className="pl-6 font-semibold tracking-wide">{item.symbol}</TableCell>
          <TableCell data-label={t("quantity")} className="tabular-nums">{Number(item.quantity).toLocaleString(language)}</TableCell>
          <TableCell data-label={t("cost")} className="tabular-nums" title={item.average_entry}>{money(item.average_entry, language)}</TableCell>
          <TableCell data-label={t("lastPricePnl")} className="tabular-nums">{money(item.current_price, language)} / {money(item.unrealized_pnl, language)}{item.current_price != null && <p className="mt-1 text-xs text-muted-foreground">{t("brokerMark")}</p>}</TableCell>
          <TableCell data-label={t("strategyState")} className="max-w-56 whitespace-normal">{phaseText}{item.conditions.filter(c => c.state !== "COMPLETED" && c.kind === (phase === "RUNNER" ? "TRAILING_STOP" : "PARTIAL_TAKE_PROFIT")).map(c => <p key={c.kind} className="mt-1 text-xs text-muted-foreground">{t("nextCondition")}: {c.kind === "TRAILING_STOP" ? t("trailingStop") : t("partialProfit")} · {money(c.price, language)}</p>)}</TableCell>
          <TableCell data-label={t("actualProtection")}><Badge variant="outline">{coverage[item.protection]}</Badge></TableCell>
          <TableCell className="pr-4"><Button variant="ghost" size="icon" aria-label={`${item.symbol} · ${t("details")}`} aria-expanded={open} aria-controls={`position-${item.position_id}`} onClick={() => setExpanded(open ? null : item.position_id)}>{open ? <ChevronUp /> : <ChevronDown />}</Button></TableCell>
        </TableRow>
        {open && <TableRow id={`position-${item.position_id}`}><TableCell colSpan={7} className="whitespace-normal bg-muted/40 px-6 py-6">
          <div className="grid gap-6 md:grid-cols-2"><div><h3 className="mb-3 font-semibold">{t("exit")}</h3>
            {item.conditions.length === 0 ? <p className="text-muted-foreground">{t("planUnverified")}</p> : <ul className="space-y-2">{item.conditions.map(c => <li key={c.kind} className="flex flex-wrap justify-between gap-2">
              <span>{c.kind === "INITIAL_STOP" ? t("initialStop") : c.kind === "PARTIAL_TAKE_PROFIT" ? t("partialProfit") : c.kind === "TRAILING_STOP" ? t("trailingStop") : c.kind === "EVENT_EXIT" ? t("eventExit") : t("timeExit")}</span>
              <span className="tabular-nums">{c.price != null ? money(c.price, language) : c.kind === "EVENT_EXIT" ? t("eventDueUnknown") : timeExitLabel(c, language)}{c.quantity != null && ` · ${c.quantity} ${t("shares")}`}{c.filled_quantity != null && ` · ${t("filled")} ${c.filled_quantity}`}{c.state === "COMPLETED" && ` · ${t("completed")}`}</span>
            </li>)}</ul>}
            {item.strategy_version && <p className="mt-4 break-words text-xs text-muted-foreground">{item.strategy_id} / {item.strategy_version}</p>}
            <PricePosition item={item} /><p className="mt-4 text-xs text-muted-foreground">{t("conditionReference")}</p>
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
