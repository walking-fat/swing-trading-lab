import { StrictMode, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { QueryClientProvider, useQuery } from "@tanstack/react-query";
import { BrowserRouter, NavLink, Route, Routes, Link, useLocation } from "react-router-dom";
import { ArrowLeft, Languages, LockKeyhole } from "lucide-react";
import { readApi } from "@/shared/api/client";
import type { components } from "@/shared/api/schema";
import { canPoll, stopForAccessLoss, queryClient } from "@/shared/api/query-client";
import { LanguageProvider, useLanguage } from "@/shared/i18n/context";
import { Button } from "@/shared/ui/button";
import { RefreshControl } from "@/shared/ui/refresh";
import { DailyPage } from "@/features/reports/section";
import { Overview } from "@/pages/overview";
import { OpportunitiesSection } from "@/features/opportunities/section";
import { PositionsSection } from "@/features/positions/section";
import "./styles.css";

function App() {
  const location = useLocation();
  const { t, toggle } = useLanguage();
  const [accessLost, setAccessLost] = useState(!canPoll());
  const session = useQuery({ queryKey: ["session"], queryFn: ({ signal }) => readApi<components["schemas"]["Principal"]>("session", signal), enabled: canPoll, staleTime: 0, refetchInterval: () => canPoll() ? 30_000 : false });
  useEffect(() => {
    if (!session.data?.expires_at) return;
    const timer = setTimeout(stopForAccessLoss, Math.max(0, Date.parse(session.data.expires_at) - Date.now()));
    return () => clearTimeout(timer);
  }, [session.data?.expires_at]);
  useEffect(() => {
    const onLost = () => setAccessLost(true);
    window.addEventListener("swing-access-lost", onLost);
    return () => window.removeEventListener("swing-access-lost", onLost);
  }, []);
  return <>
    <a href="#main" className="sr-only focus:not-sr-only">{t("overview")}</a>
    <header className="border-b bg-card"><div className="mx-auto flex max-w-6xl flex-wrap items-center gap-x-8 gap-y-3 px-5 py-4 sm:px-8">
      <Link to="/" className="flex items-center gap-2.5 font-semibold tracking-tight"><span className="brand-mark" aria-hidden="true">s</span><span>Swing <span className="font-normal text-muted-foreground">Notes</span></span></Link>
      <nav className="order-3 flex w-full min-w-0 gap-4 overflow-x-auto text-[13px] sm:text-sm lg:order-none lg:w-auto lg:gap-6" aria-label="Main">
        {([{ to: "/", label: "overview", mobile: "navOverview" }, { to: "/positions", label: "positions", mobile: "navPositions" }, { to: "/opportunities", label: "opportunities", mobile: "navResearch" }, { to: "/daily", label: "daily", mobile: "navDaily" }] as const).map(item => <NavLink key={item.to} to={item.to} end={item.to === "/"} className="flex min-h-11 flex-1 shrink-0 items-center justify-center whitespace-nowrap lg:min-h-0 lg:flex-none"><span className="sm:hidden">{t(item.mobile)}</span><span className="hidden sm:inline">{t(item.label)}</span></NavLink>)}
      </nav>
      <div className="ml-auto flex items-center gap-4"><span className="hidden items-center gap-1.5 text-xs text-muted-foreground md:flex"><LockKeyhole size={13} />{t("private")}</span><Button variant="ghost" size="icon" aria-label={t("language")} title={t("language")} onClick={toggle}><Languages size={18} /></Button></div>
    </div></header>
    <main id="main" className="mx-auto max-w-6xl px-5 pb-10 pt-8 sm:px-8 sm:pt-10">
      {accessLost ? <section className="panel p-6" role="alert"><h1 className="text-xl">{t("login")}</h1><p className="mt-3 text-muted-foreground">{t("loginBody")}</p></section> : <><RefreshControl key={location.pathname + location.search} /><Routes>
        <Route path="/" element={<Overview />} />
        <Route path="/daily" element={<DailyPage />} />
        <Route path="/daily/:sessionDate" element={<DailyPage />} />
        <Route path="/positions" element={<><div className="page-heading"><h1>{t("positions")}</h1></div><PositionsSection full /></>} />
        <Route path="/opportunities" element={<><Link className="mb-5 inline-flex items-center gap-2 text-sm text-muted-foreground" to="/"><ArrowLeft size={15} />{t("back")}</Link><div className="page-heading"><h1>{t("opportunities")}</h1></div><OpportunitiesSection full /></>} />
        <Route path="*" element={<><h1 className="mb-5 text-2xl">{t("notFound")}</h1><Link to="/">{t("back")}</Link></>} />
      </Routes></>}
    </main>
    <footer className="mx-auto flex max-w-6xl flex-wrap justify-between gap-3 px-5 pb-8 text-xs text-muted-foreground sm:px-8"><span>Swing Notes</span><span>{t("footer")}</span></footer>
  </>;
}

createRoot(document.getElementById("root")!).render(<StrictMode><LanguageProvider><QueryClientProvider client={queryClient}><BrowserRouter><App /></BrowserRouter></QueryClientProvider></LanguageProvider></StrictMode>);
