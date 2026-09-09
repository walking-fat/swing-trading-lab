import { useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { RefreshCw } from "lucide-react";
import { canPoll } from "@/shared/api/query-client";
import { refreshActiveQueries } from "@/shared/api/refresh";
import { useLanguage } from "@/shared/i18n/context";
import { Button } from "./button";

export function RefreshControl() {
  const client = useQueryClient();
  const { t } = useLanguage();
  const [status, setStatus] = useState<"idle" | "loading" | "complete" | "failed">("idle");
  const refreshing = status === "loading";

  async function refresh() {
    if (refreshing || !canPoll()) return;
    setStatus("loading");
    try {
      await refreshActiveQueries(client);
      if (canPoll()) setStatus("complete");
    } catch {
      setStatus("failed");
    }
  }

  return <div className="flex flex-col items-end gap-2">
    <Button variant="outline" disabled={refreshing} onClick={() => void refresh()}>
      <RefreshCw size={15} className={refreshing ? "motion-safe:animate-spin" : ""} />
      {t(refreshing ? "refreshing" : "refresh")}
    </Button>
    <span className="sr-only" aria-live="polite">{status === "complete" ? t("refreshComplete") : ""}</span>
    {status === "failed" && <p role="alert" className="max-w-60 text-right text-xs text-destructive">{t("refreshFailed")}</p>}
  </div>;
}
