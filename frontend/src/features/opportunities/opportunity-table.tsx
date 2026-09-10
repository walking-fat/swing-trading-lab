import { Fragment, useState } from "react";
import { ChevronDown, ChevronUp } from "lucide-react";
import type { Opportunity } from "./queries";
import { useLanguage } from "@/shared/i18n/context";
import { Button } from "@/shared/ui/button";
import { Badge } from "@/shared/ui/badge";
import { Table, TableHeader, TableHead, TableBody, TableRow, TableCell } from "@/shared/ui/table";
import type { Position } from "@/features/positions/queries";
import { PaperContext } from "./paper-context";

export function tradingTime(value: string | null | undefined, language: string) {
  if (!value) return "—";
  return new Intl.DateTimeFormat(language === "zh" ? "zh-CN" : "en-US", {
    timeZone: "America/New_York", month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  }).format(new Date(value));
}

export function OpportunityTable({ items, positions, holdingsVerified }: { items: Opportunity[]; positions: Position[]; holdingsVerified: boolean }) {
  const { t, language } = useLanguage();
  const [expanded, setExpanded] = useState<string | null>(null);
  return <Table className="responsive-table">
    <TableHeader><TableRow>
      <TableHead className="pl-6">{t("symbol")}</TableHead><TableHead>{t("entry")}</TableHead>
      <TableHead>{t("stop")}</TableHead><TableHead>{t("state")}</TableHead>
      <TableHead>{t("paperContext")}</TableHead><TableHead>{t("until")}</TableHead><TableHead><span className="sr-only">{t("details")}</span></TableHead>
    </TableRow></TableHeader>
    <TableBody>{items.map(item => {
      const open = expanded === item.evaluation_id;
      return <Fragment key={item.evaluation_id}>
        <TableRow>
          <TableCell className="pl-6 font-semibold tracking-wide">{item.symbol}</TableCell>
          <TableCell data-label={t("entry")} className="tabular-nums">${item.entry_trigger} <span className="text-muted-foreground">–</span> ${item.maximum_entry}</TableCell>
          <TableCell data-label={t("stop")} className="tabular-nums">${item.initial_stop}</TableCell>
          <TableCell data-label={t("state")}><Badge variant="outline" className="font-normal">{t(item.entry_status)}</Badge></TableCell>
          <TableCell data-label={t("paperContext")}><PaperContext item={item} position={positions.find(p => p.symbol === item.symbol)} holdingsVerified={holdingsVerified} /></TableCell>
          <TableCell data-label={t("until")} className="text-muted-foreground tabular-nums">{tradingTime(item.expires_at, language)}</TableCell>
          <TableCell className="pr-4"><Button variant="ghost" size="icon" aria-label={`${item.symbol} · ${t("details")}`} aria-expanded={open} aria-controls={`details-${item.evaluation_id}`} onClick={() => setExpanded(open ? null : item.evaluation_id)}>{open ? <ChevronUp /> : <ChevronDown />}</Button></TableCell>
        </TableRow>
        {open && <TableRow id={`details-${item.evaluation_id}`}><TableCell colSpan={7} className="whitespace-normal bg-muted/40 px-6 py-6">
          <div className="grid gap-6 md:grid-cols-2">
            <div><h3 className="mb-2 font-medium">{t("reason")}</h3><p className="text-muted-foreground">{item.rationale}</p>
              <h3 className="mb-2 mt-4 font-medium">{t("exit")}</h3><p className="text-muted-foreground">{item.exit_guidance}</p>
              <p className="mt-2 text-xs text-muted-foreground">{t("sourceLanguage")}</p>
            </div>
            <div><h3 className="mb-2 font-medium">{t("windows")}</h3>{item.entry_windows.map(w => <p key={w.opens_at} className="mb-1 text-muted-foreground">{tradingTime(w.opens_at, language)} — {tradingTime(w.closes_at, language)}</p>)}
              <p className="mt-4 break-words text-muted-foreground">{t("strategy")}: {item.strategy_id} / {item.strategy_version}</p>
              <p className="mt-1 text-muted-foreground">{t("signalDate")}: {item.signal_session}</p>
            </div>
          </div>
        </TableCell></TableRow>}
      </Fragment>;
    })}</TableBody>
  </Table>;
}
