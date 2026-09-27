import { CircleDashed } from "lucide-react";
import { ApiError } from "@/shared/api/client";
import { useLanguage } from "@/shared/i18n/context";

export function DataState({ loading = false, error = null }: { loading?: boolean; error?: Error | null }) {
  const { t } = useLanguage();
  const login = error instanceof ApiError && error.needsLogin;
  return <div className="flex items-start gap-3 px-6 py-8" role={error ? "alert" : "status"}>
    <CircleDashed size={20} className="mt-0.5 shrink-0 text-muted-foreground" aria-hidden="true" />
    <div><p className="font-medium leading-6">{loading ? t("loading") : login ? t("login") : error ? t("failed") : t("empty")}</p>
      {!loading && <p className="mt-1 max-w-xl text-sm text-muted-foreground">{login ? t("loginBody") : error ? t("failedBody") : t("emptyBody")}</p>}
    </div>
  </div>;
}
