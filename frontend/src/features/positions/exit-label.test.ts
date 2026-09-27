import { describe, expect, it } from "vitest";
import { timeExitLabel } from "./exit-label";

describe("immutable plan exit labels", () => {
  it("keeps legacy fixed ten-day semantics", () => {
    expect(timeExitLabel({ holding_day: 10, trigger_time_et: "15:45" }, "en"))
      .toBe("10 holding days · 15:45 NY");
  });
  it("separates conditional review day from hard cap and includes shortened sessions", () => {
    const condition = { exit_policy: "conditional-hold-v1", holding_day: 10, maximum_holding_day: 15 };
    const en = timeExitLabel(condition, "en");
    expect(en).toContain("reassessment from holding day 10");
    expect(en).toContain("maximum 15 days");
    expect(en).toContain("15 minutes before close");
    expect(en).toContain("exit sooner");
    expect(timeExitLabel(condition, "zh")).toContain("条件失效可提前退出");
  });
  it("does not treat an unknown policy as fixed ten days", () => {
    expect(timeExitLabel({ exit_policy: "future-policy", holding_day: 10 }, "en"))
      .toBe("Exit schedule unverified");
  });
  it("does not invent a maximum when policy evidence is incomplete", () => {
    expect(timeExitLabel({ exit_policy: "conditional-hold-v1", holding_day: 10 }, "en"))
      .toBe("Conditional hold schedule unverified");
  });
});
