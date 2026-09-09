import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { LanguageProvider } from "@/shared/i18n/context";
import { positionsAreStale, positionsQuery, type Position, type Positions } from "./queries";
import { PositionsSection } from "./section";

function fixture(): Positions {
  const now = new Date().toISOString();
  const items: Position[] = Array.from({ length: 6 }, (_, i) => ({
    position_id: `00000000-0000-0000-0000-00000000000${i}`,
    symbol: `P0${i + 1}`, quantity: "5", average_entry: "100.00", current_price: null,
    unrealized_pnl: null, price_status: "NOT_RECORDED", observed_at: now,
    plan_id: null, strategy_id: null, strategy_version: null, strategy_phase: null,
    strategy_observed_at: null, conditions: [], protection: "UNKNOWN", protected_quantity: null,
    protective_orders: [], attention: true, reason_codes: [], execution_authority: false,
  }));
  return { schema_version: "ui-positions-v1", generated_at: now, availability: "AVAILABLE",
    freshness: "FRESH", observed_at: now, fresh_until: new Date(Date.now() + 120_000).toISOString(),
    reconciliation: "CLEAR", account: null, total: 6, attention_total: 6, items,
    reason_codes: [], execution_authority: false };
}
function render(data: Positions, full = false) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  client.setQueryData(positionsQuery.queryKey, data);
  const html = renderToStaticMarkup(<LanguageProvider><MemoryRouter><QueryClientProvider client={client}><PositionsSection full={full} /></QueryClientProvider></MemoryRouter></LanguageProvider>);
  client.clear();
  return html;
}

describe("position views", () => {
  it("limits overview to five rows while preserving the full attention count", () => {
    const html = render(fixture());
    expect(html).toContain("P05");
    expect(html).not.toContain("P06");
    expect(html).toContain("6");
    expect(html).toContain('href="/positions"');
    expect(html).toContain("including rows not shown");
  });
  it("shows the complete list on its separate page", () => {
    expect(render(fixture(), true)).toContain("P06");
  });
  it("ages evidence independently of successful HTTP requests", () => {
    const data = fixture();
    expect(positionsAreStale(data, Date.parse(data.fresh_until!) - 1)).toBe(false);
    expect(positionsAreStale(data, Date.parse(data.fresh_until!))).toBe(true);
    expect(render({ ...data, freshness: "STALE" })).toContain("Past observation");
  });
  it("does not render unavailable evidence as a verified empty account", () => {
    expect(render({ ...fixture(), availability: "UNAVAILABLE", items: [], total: null })).toContain("does not mean the account is empty");
  });
});
