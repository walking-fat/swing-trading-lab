import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { LanguageProvider } from "@/shared/i18n/context";
import { opportunitiesQuery, type Opportunities, type Opportunity } from "./queries";
import { OpportunitiesSection } from "./section";
import { PaperContext } from "./paper-context";

function fixture(): Opportunities {
  const now = new Date().toISOString();
  const items: Opportunity[] = ["MRK", "XOM", "MSFT", "AMZN"].map((symbol, i) => ({
    rank: i + 1, symbol, action: "RESEARCH", evaluation_id: `00000000-0000-0000-0000-00000000000${i}`,
    source_decision_hash: "a".repeat(64), source_input_hash: "b".repeat(64), parameter_hash: "c".repeat(64),
    signal_session: "2026-09-08", strategy_id: "test", strategy_version: "v1", signal_status: "ACCEPTED",
    rationale: "Research setup", entry_trigger: "100.00", maximum_entry: "102.00", initial_stop: "95.00",
    pullback_low: "98.00", fixed_signal_atr14: "2.00", exit_policy: "trend-pullback-v1-conditional-exits",
    exit_guidance: "Conditional exit", valid_from: now, expires_at: now, entry_windows: [],
    entry_status: "WINDOW_OPEN_PRICE_UNCHECKED", latest_price_verified: false, research_only: true,
    real_account_action: "NOT_ASSESSED", execution_authority: false, price_check: "NOT_CHECKED", market_observation: null,
  }));
  return { schema_version: "ui-opportunities-v1", generated_at: now, availability: "AVAILABLE", freshness: "UNKNOWN",
    reason_codes: [], source_checked_at: now, source_as_of: null, signal_session: "2026-09-08",
    strategy_id: "test", strategy_version: "v1", evaluated_symbols: 100, total: items.length, active_total: items.length,
    items, latest_price_verified: false, research_only: true, real_account_action: "NOT_ASSESSED", execution_authority: false };
}

function render(data: Opportunities) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(opportunitiesQuery.queryKey, data);
  const html = renderToStaticMarkup(<LanguageProvider><MemoryRouter><QueryClientProvider client={client}><OpportunitiesSection /></QueryClientProvider></MemoryRouter></LanguageProvider>);
  client.clear();
  return html;
}

describe("research context", () => {
  it("shows the evaluated population separately from qualifying results without implying plan eligibility", () => {
    const html = render(fixture());
    expect(html).toMatch(/Evaluated<\/dt><dd[^>]*>100<\/dd>/);
    expect(html).toMatch(/Research qualified<\/dt><dd[^>]*>4<\/dd>/);
    expect(html).toContain("Research time window");
    expect(html).toContain("Window open · price unchecked");
    expect(html).toContain("Paper holdings and plan records are shown separately.");
    expect(html).toContain("Latest price not checked");
    expect(html).toContain("They are not a current quote");
    expect(html).toContain("Source checked:");
    expect(html).toContain("MRK");
  });

  it("keeps verified zero results distinct from unavailable counts", () => {
    const data = fixture();
    const empty = render({ ...data, availability: "EMPTY", items: [], total: 0, active_total: 0 });
    expect(empty).toMatch(/Evaluated<\/dt><dd[^>]*>100<\/dd>/);
    expect(empty).toMatch(/Research qualified<\/dt><dd[^>]*>0<\/dd>/);
    const unavailable = render({ ...data, availability: "UNAVAILABLE", items: [], total: null, active_total: null, evaluated_symbols: null });
    expect(unavailable).not.toContain("<dd");
  });

  it("links fresh Paper holdings without treating a recorded fill as current ownership", () => {
    const item = fixture().items[0];
    item.paper_plan = { plan_id: "plan-1", status: "FILL_RECORDED", checked_at: new Date().toISOString() };
    const renderContext = (holdingsVerified: boolean, held: boolean) => renderToStaticMarkup(
      <LanguageProvider><MemoryRouter><PaperContext item={item} holdingsVerified={holdingsVerified}
        position={held ? { position_id: "position-1" } : undefined} /></MemoryRouter></LanguageProvider>);
    const held = renderContext(true, true);
    expect(held).toContain("Paper position open");
    expect(held).toContain('/positions#holding-position-1');
    expect(held).toContain("Entry fill recorded");
    const closed = renderContext(true, false);
    expect(closed).toContain("No position observed");
    expect(closed).not.toContain("Paper position open");
    const stale = renderContext(false, true);
    expect(stale).toContain("Holdings not verified");
    expect(stale).not.toContain("Paper position open");
    expect(stale).not.toContain("No position observed");
  });
});
