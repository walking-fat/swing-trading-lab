import { describe, expect, it } from "vitest";
import { renderToStaticMarkup } from "react-dom/server";
import { MemoryRouter } from "react-router-dom";
import { LanguageProvider } from "@/shared/i18n/context";
import { ReportText } from "./section";
import type { Report } from "./queries";

describe("saved reports", () => {
  it("escapes report HTML and preserves historical metadata and a stable report link", () => {
    const report: Report = { report_id: "00000000-0000-0000-0000-000000000001", session_date: "2026-09-01", created_at: "2026-09-02T00:00:00Z", evidence_as_of: "2026-09-01T22:00:00Z", source_hash: "a".repeat(64), report_hash: "b".repeat(64), strategy_id: "test", strategy_version: "test", language: "und", summary: 'Entry range is $62.93 to $63.47. No fills. <script>alert("x")</script>', sections: [{ kind: "risk_observations", paragraphs: ['<img src="x" onerror="alert(1)">'] }], historical: true, execution_authority: false };
    const html = renderToStaticMarkup(<LanguageProvider><MemoryRouter><ReportText report={report} detail /></MemoryRouter></LanguageProvider>);
    expect(html).not.toContain("<script>");
    expect(html).not.toContain("<img");
    expect(html).toContain("&lt;script&gt;");
    expect(html).toContain("reportId=00000000");
    expect(html).toContain("language not recorded");
    expect(html).toContain("Evidence through");
    expect(html).toContain("Entry range is $62.93 to $63.47.</li>");
    expect(html).toContain(">No fills. &lt;script&gt;");
  });
});
