import { useEffect, useState } from "react";
import { queryOptions, useQuery } from "@tanstack/react-query";
import { readApi } from "@/shared/api/client";
import { canPoll } from "@/shared/api/query-client";
import type { components } from "@/shared/api/schema";
import { useLanguage } from "@/shared/i18n/context";
import { tradingTime } from "@/features/opportunities/opportunity-table";

const funnelQuery = queryOptions({ queryKey: ["funnel"], queryFn: ({ signal }) => readApi<components["schemas"]["FunnelView"]>("funnel", signal), enabled: canPoll, staleTime: 30_000, refetchInterval: () => canPoll() ? 60_000 : false });

const strategyQuery = queryOptions({ queryKey: ["strategy"], queryFn: ({ signal }) => readApi<components["schemas"]["StrategyView"]>("strategy", signal), enabled: canPoll, staleTime: 300_000, refetchInterval: () => canPoll() ? 300_000 : false });
const systemQuery = queryOptions({ queryKey: ["system"], queryFn: ({ signal }) => readApi<components["schemas"]["SystemView"]>("system", signal), enabled: canPoll, staleTime: 30_000, refetchInterval: () => canPoll() ? 60_000 : false });

export function SystemAlerts() {
  const { t } = useLanguage();
  const system = useQuery(systemQuery);
  const strategy = useQuery(strategyQuery);
  const alerts = system.isError ? [] : system.data?.alerts ?? [];
  const frozen = !strategy.isError && strategy.data?.action === "FROZEN";
  if (!alerts.length && !frozen && !system.isError) return null;
  return <aside role="alert" className="rounded-xl border border-amber-600/30 bg-amber-500/5 p-5 text-sm">
    {system.isError && <p>{t("systemUnavailable")}</p>}
    {frozen && <p>{t("frozenStrategy")}</p>}
    {!!alerts.length && <><p className="font-medium">{system.data?.alert_total} {t("activeAlerts")}</p>{alerts.slice(0, 5).map((alert, i) => <p key={i} className="mt-2 break-words">{alert.kind} · {alert.state} · {alert.reason_code}</p>)}{alerts.length > 5 && <a href="#system-alert-details" className="mt-3 inline-block underline">{t("all")}</a>}</>}
  </aside>;
}

export function ContextSection() {
  const { t, language } = useLanguage();
  const strategy = useQuery(strategyQuery);
  const system = useQuery(systemQuery);
  const opportunities = useQuery(funnelQuery);
  const [clock, setClock] = useState(Date.now());
  useEffect(() => { const timer = setInterval(() => setClock(Date.now()), 5000); return () => clearInterval(timer); }, []);
  const research = !opportunities.isError ? opportunities.data : undefined;
  const current = !strategy.isError ? strategy.data : undefined;
  const oldAssessment = !current?.assessment_fresh_until || clock >= Date.parse(current.assessment_fresh_until);
  return <section id="system-context" className="panel divide-y">
    <details className="p-6"><summary className="cursor-pointer font-medium">{t("funnel")}</summary><p className="mt-3 text-xs text-muted-foreground">{t("funnelNote")}</p>
      {research ? <><dl className="mt-5 grid grid-cols-2 gap-5 sm:grid-cols-4">{[{ label: t("evaluated"), value: research.evaluated }, { label: t("qualified"), value: research.qualified }, { label: t("capacitySkipped"), value: research.capacity_skipped }, { label: t("activeWindows"), value: research.active_windows }, { label: t("savedPlans"), value: research.saved_plan_symbols }, { label: t("entryOrders"), value: research.entry_order_symbols }, { label: t("entryFills"), value: research.filled_symbols }].map(item => <div key={item.label}><dt className="text-xs text-muted-foreground">{item.label}</dt><dd className="mt-2 text-xl tabular-nums">{item.value ?? "—"}</dd></div>)}</dl><p className="mt-5 text-xs text-muted-foreground">{t("signalDate")}: {research.session_date ?? "—"} · {t("priceUnchecked")}</p></> : <p className="mt-4 text-sm text-muted-foreground">{t("failed")}</p>}
    </details>
    <details className="p-6"><summary className="cursor-pointer font-medium">{t("strategy")}</summary>
      {current?.availability === "AVAILABLE" ? <div className="mt-4 space-y-3 text-sm"><p>{current.strategy_id} / {current.version}</p><p>{current.action} · {tradingTime(current.activated_at, language)} NY</p><p className="break-words text-muted-foreground">{current.reason_codes.join(" · ")}</p><p>{t("assessment")}: {current.assessment_status ?? t("UNVERIFIED")}{oldAssessment && ` · ${t("pastAssessment")}`}</p><p className="text-xs text-muted-foreground">{t("evidenceCutoff")}: {tradingTime(current.assessment_as_of, language)} NY</p><p className="break-words text-muted-foreground">{current.assessment_reasons.join(" · ")}</p><p className="break-all text-xs text-muted-foreground">{t("sourceEvidence")}: {current.parameter_hash}</p></div> : <p className="mt-4 text-sm text-muted-foreground">{t("failed")}</p>}
    </details>
    <details className="p-6"><summary className="cursor-pointer font-medium">{t("systemContext")}</summary><p id="system-alert-details" className="mt-3 text-xs leading-6 text-muted-foreground">{t("observationNotHealth")}</p>
      {system.data && !system.isError ? <div className="mt-4 space-y-4">{system.data.sources.map(source => <div key={source.source} className="flex flex-wrap justify-between gap-2 text-sm"><span>{t(source.source)}</span><span className="text-muted-foreground">{tradingTime(source.observed_at, language)} · NY</span></div>)}{system.data.alerts.map((alert, i) => <p key={i} className="break-words text-sm">{alert.kind} · {alert.state} · {alert.reason_code}</p>)}</div> : <p className="mt-4 text-sm text-muted-foreground">{t("systemUnavailable")}</p>}
    </details>
  </section>;
}
