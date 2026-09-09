import { useQuery } from "@tanstack/react-query";
import { Compass } from "lucide-react";
import { guidanceQuery } from "./queries";
import { useLanguage } from "@/shared/i18n/context";
import { Badge } from "@/shared/ui/badge";
import { DataState } from "@/shared/ui/data-state";

export function GuidanceSection() {
  const { t } = useLanguage();
  const query = useQuery(guidanceQuery);
  return <section className="panel guidance-panel" aria-labelledby="guidance-heading">
    <div className="section-heading"><div><h2 id="guidance-heading">{t("guidance")}</h2><p>{t("guidanceNote")}</p></div><Badge variant="outline">{t("readOnly")}</Badge></div>
    {query.isPending ? <DataState loading /> : query.isError ? <DataState error={query.error} /> : <div className="flex items-start gap-4 px-6 pb-7">
      <span className="flex size-11 shrink-0 items-center justify-center rounded-full bg-accent text-primary"><Compass size={21} /></span>
      <div><h3 className="font-medium">{t("notAssessed")}</h3><p className="mt-2 max-w-2xl text-sm leading-7 text-muted-foreground">{t("guidanceBody")}</p></div>
    </div>}
  </section>;
}
