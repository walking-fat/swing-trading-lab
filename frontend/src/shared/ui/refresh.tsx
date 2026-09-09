import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";
import { canPoll } from "@/shared/api/query-client";
import { refreshActiveQueries } from "@/shared/api/refresh";
import { useLanguage } from "@/shared/i18n/context";
import { tradingTime } from "@/features/opportunities/opportunity-table";
import { Button } from "./button";

export function RefreshControl() {
  const client = useQueryClient();
  const { t, language } = useLanguage();
  const [refreshing, setRefreshing] = useState(false);
  const [checkedAt, setCheckedAt] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);

  async function refresh() {
    if (refreshing || !canPoll()) return;
    setRefreshing(true);
    setFailed(false);
    try {
      await refreshActiveQueries(client);
      if (canPoll()) setCheckedAt(new Date().toISOString());
    } catch {
      setFailed(true);
    } finally {
      setRefreshing(false);
    }
  }

  return <div className="mb-5 flex flex-wrap items-center justify-between gap-3 text-xs text-muted-foreground">
    <div aria-live="polite">
      <p>{failed ? t("refreshFailed") : checkedAt ? `${t("pageChecked")}: ${tradingTime(checkedAt, language)} · NY` : t("autoRefresh")}</p>
      <p className="mt-1">{t("refreshNote")}</p>
    </div>
    <Button variant="outline" disabled={refreshing} onClick={() => void refresh()}>
      <RefreshCw size={15} className={refreshing ? "motion-safe:animate-spin" : ""} />
      {t(refreshing ? "refreshing" : "refresh")}
    </Button>
  </div>;
}
