import type { components } from "@/shared/api/schema";
import { useLanguage } from "@/shared/i18n/context";
import { Badge } from "@/shared/ui/badge";
import { tradingTime } from "@/features/opportunities/opportunity-table";

function readable(value: string | null | undefined) {
  if (!value) return "—";
  const words = value.replace(/[_-]+/g, " ").toLowerCase();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export function StrategyContent({ strategy, oldAssessment }: {
  strategy: components["schemas"]["StrategyView"];
  oldAssessment: boolean;
}) {
  const { t, language } = useLanguage();
  const reasons: Record<string, string> = {
    OWNER_AUTHORIZED_UNPROVEN_PAPER_RESEARCH: t("unprovenResearch"),
    PROMOTED_RUNTIME_SAMPLE_INSUFFICIENT: t("insufficientSample"),
  };
  const explanation = [...new Set([...strategy.reason_codes, ...strategy.assessment_reasons])];
  return <div className="mt-5 space-y-5 text-sm">
    <div className="flex flex-wrap items-center justify-between gap-3">
      <h3 className="break-words text-base font-semibold">{readable(strategy.strategy_id)}</h3>
      <Badge variant="outline">{strategy.action === "EXPERIMENTAL" ? t("experimental") : readable(strategy.action)}</Badge>
    </div>
    <dl className="grid gap-4 rounded-lg bg-muted/60 p-4 sm:grid-cols-2">
      <div><dt className="text-xs text-muted-foreground">{t("assessment")}</dt>
        <dd className="mt-1 font-medium">{strategy.assessment_status === "INSUFFICIENT" ? t("moreEvidence") : readable(strategy.assessment_status)}</dd>
        {oldAssessment && <p className="mt-1 text-xs text-muted-foreground">{t("pastAssessment")}</p>}
      </div>
      <div><dt className="text-xs text-muted-foreground">{t("evidenceCutoff")}</dt>
        <dd className="mt-1">{tradingTime(strategy.assessment_as_of, language)} · NY</dd>
      </div>
    </dl>
    {explanation.length > 0 && <ul className="max-w-prose list-disc space-y-2 pl-5 leading-7 marker:text-muted-foreground">
      {explanation.map(reason => <li key={reason}>{reasons[reason] ?? readable(reason)}</li>)}
    </ul>}
    <details className="border-t pt-4 text-xs text-muted-foreground">
      <summary className="cursor-pointer">{t("technicalDetails")}</summary>
      <dl className="mt-3 space-y-3 break-words">
        <div><dt>{t("strategyVersion")}</dt><dd className="mt-1">{strategy.strategy_id} / {strategy.version}</dd></div>
        <div><dt>{t("activatedAt")}</dt><dd className="mt-1">{tradingTime(strategy.activated_at, language)} · NY</dd></div>
        <div><dt>{t("recordedCodes")}</dt><dd className="mt-1 break-all">{[strategy.action, strategy.assessment_status, ...explanation].filter(Boolean).join(" · ")}</dd></div>
        <div><dt>{t("sourceEvidence")}</dt><dd className="mt-1 break-all">{strategy.parameter_hash ?? "—"}</dd></div>
      </dl>
    </details>
  </div>;
}
