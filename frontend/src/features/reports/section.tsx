import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { latestAnalysisQuery, type Report, type Reports } from "./queries";
import { readApi, ApiError } from "@/shared/api/client";
import { canPoll } from "@/shared/api/query-client";
import { tradingTime } from "@/features/opportunities/opportunity-table";
import { useLanguage } from "@/shared/i18n/context";
import { DataState } from "@/shared/ui/data-state";
import { Button } from "@/shared/ui/button";
import { PageHeading } from "@/shared/ui/page-heading";

function reportLink(item: Report) {
  return `/daily/${item.session_date}?reportId=${encodeURIComponent(item.report_id)}`;
}

export function ReportText({ report, detail = false }: { report: Report; detail?: boolean }) {
  const { t, language } = useLanguage();
  const sentences = [...new Intl.Segmenter(undefined, { granularity: "sentence" }).segment(report.summary)].map(item => item.segment.trim()).filter(Boolean);
  return <article>
    <div className="mb-4 flex flex-wrap items-center justify-between gap-3"><Link to={reportLink(report)} className="text-lg font-semibold tracking-tight underline-offset-4 hover:underline">{report.session_date}</Link><span className="text-xs text-muted-foreground">{t("originalReport")}</span></div>
    {sentences.length > 1 ? <ul className="max-w-prose list-disc space-y-2 pl-5 text-sm leading-6 marker:text-primary/60">{sentences.map((sentence, i) => <li key={i} className="whitespace-pre-wrap break-words">{sentence}</li>)}</ul> : <p className="max-w-prose whitespace-pre-wrap break-words text-sm leading-6">{report.summary}</p>}
    <div className="mt-5 flex flex-wrap gap-x-6 gap-y-1 border-t pt-3 text-xs text-muted-foreground"><p>{t("reportCreated")}: {tradingTime(report.created_at, language)} · NY</p><p>{t("evidenceCutoff")}: {tradingTime(report.evidence_as_of, language)} · NY</p></div>
    {detail && <div className="mt-8 space-y-7">{report.sections.filter(section => section.paragraphs.length > 0).map(section => <section key={section.kind}><h2 className="mb-3 font-semibold">{t(section.kind)}</h2><ul className="max-w-prose list-disc space-y-3 pl-5 text-sm leading-7 marker:text-muted-foreground">{section.paragraphs.map((paragraph, i) => <li key={i} className="whitespace-pre-wrap break-words">{paragraph}</li>)}</ul></section>)}<details className="border-t pt-4 text-xs text-muted-foreground"><summary className="cursor-pointer">{t("details")}</summary><p className="mt-3 break-all">{report.strategy_id} / {report.strategy_version}</p><p className="mt-2 break-all">{t("sourceEvidence")}: {report.source_hash}</p><p className="mt-2 break-all">{t("reportEvidence")}: {report.report_hash}</p></details></div>}
  </article>;
}

export function AnalysisSection() {
  const { t } = useLanguage();
  const query = useQuery(latestAnalysisQuery);
  return <section className="panel p-6"><div className="mb-5 flex flex-wrap justify-between gap-3"><div><h2 className="text-lg font-semibold tracking-tight leading-6">{t("analysis")}</h2><p className="mt-1.5 max-w-prose text-sm leading-6 text-muted-foreground">{t("historicalReport")}</p></div><Link className="text-sm underline underline-offset-4" to="/daily">{t("daily")}</Link></div>
    {query.isPending ? <DataState loading /> : query.isError || !query.data || query.data.availability === "UNAVAILABLE" ? <p role="alert" className="text-sm text-muted-foreground">{t("failed")}</p> : query.data.items.length === 0 ? <p className="text-sm text-muted-foreground">{t("noReports")}</p> : <ReportText report={query.data.items[0]} />}
  </section>;
}

export function DailyPage() {
  const { t } = useLanguage();
  const { sessionDate } = useParams();
  const [params] = useSearchParams();
  const [cursors, setCursors] = useState<(string | null)[]>([null]);
  const cursor = cursors[cursors.length - 1];
  const reportId = params.get("reportId");
  const endpoint = sessionDate ? `daily-reviews/${encodeURIComponent(sessionDate)}${reportId ? `?report_id=${encodeURIComponent(reportId)}` : ""}` : `daily-reviews?limit=20${cursor ? `&cursor=${encodeURIComponent(cursor)}` : ""}`;
  const query = useQuery({ queryKey: ["daily", endpoint], queryFn: ({ signal }) => readApi<Reports>(endpoint, signal), enabled: canPoll, staleTime: 300_000, refetchInterval: !sessionDate && !cursor ? () => canPoll() ? 300_000 : false : false });
  return <><PageHeading title={t("daily")}>{sessionDate && <Link className="text-sm underline" to="/daily">{t("all")}</Link>}</PageHeading><p className="mb-6 text-sm text-muted-foreground">{t("historicalReport")}</p>
    {query.isPending ? <DataState loading /> : query.isError || !query.data || query.data.availability === "UNAVAILABLE" ? <section className="panel p-6" role="alert">{query.error instanceof ApiError && query.error.status === 404 ? t("reportNotFound") : t("failed")}</section> : query.data.items.length === 0 ? <section className="panel p-6">{t("noReports")}</section> : <div className="space-y-5">{query.data.items.map(item => <section key={item.report_id} className="panel p-6"><ReportText report={item} detail={!!sessionDate} /></section>)}</div>}
    {!sessionDate && <div className="mt-5 flex justify-end gap-3"><Button variant="outline" disabled={cursors.length === 1} onClick={() => setCursors(cursors.slice(0, -1))}>{t("previous")}</Button><Button variant="outline" disabled={query.isError || !query.data?.next_cursor} onClick={() => setCursors([...cursors, query.data!.next_cursor ?? null])}>{t("next")}</Button></div>}
  </>;
}
