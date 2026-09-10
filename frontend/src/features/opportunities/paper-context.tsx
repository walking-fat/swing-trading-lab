import { Link } from "react-router-dom";
import type { Opportunity } from "./queries";
import type { Position } from "@/features/positions/queries";
import { useLanguage } from "@/shared/i18n/context";

export function PaperContext({ item, position, holdingsVerified }: {
  item: Opportunity; position?: Pick<Position, "position_id">; holdingsVerified: boolean;
}) {
  const { t } = useLanguage();
  const labels = {
    PLAN_PENDING: "paperPlanPending", PLAN_CANCELED: "paperPlanCanceled", PLAN_EXPIRED: "paperPlanExpired",
    ENTRY_PENDING: "paperEntryPending", ENTRY_SUBMITTED: "paperEntrySubmitted", FILL_RECORDED: "paperFillRecorded",
    ENTRY_CANCELED: "paperEntryCanceled", ENTRY_EXPIRED: "paperEntryExpired", ENTRY_REJECTED: "paperEntryRejected",
    UNKNOWN: "paperPlanUnknown",
  } as const;
  const status = t(labels[item.paper_plan?.status ?? "UNKNOWN"]);
  return <div className="space-y-1 whitespace-normal text-sm">
    {holdingsVerified && position ? <>
      <Link className="font-medium text-primary underline underline-offset-4" to={`/positions#holding-${position.position_id}`}>{t("paperPositionOpen")}</Link>
      <p className="text-xs text-muted-foreground">{status}</p>
    </> : <>
      <p>{status}</p>
      <p className="text-xs text-muted-foreground">{t(holdingsVerified ? "paperNoPosition" : "paperHoldingsUnknown")}</p>
    </>}
  </div>;
}
