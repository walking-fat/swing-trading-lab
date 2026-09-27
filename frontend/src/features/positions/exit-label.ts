type TimeExitCondition = {
  holding_day?: number | null;
  trigger_time_et?: string | null;
  exit_policy?: string | null;
  maximum_holding_day?: number | null;
};

export function timeExitLabel(condition: TimeExitCondition, language: string): string {
  if (condition.exit_policy === "conditional-hold-v1") {
    if (condition.holding_day == null || condition.maximum_holding_day == null) {
      return language === "zh" ? "条件延期日程尚未核实" : "Conditional hold schedule unverified";
    }
    return language === "zh"
      ? `第 ${condition.holding_day} 个持仓交易日起逐日重评；最长 ${condition.maximum_holding_day} 日。时间边界为 15:45 NY 或收盘前 15 分钟（较早者）；条件失效可提前退出。`
      : `Daily reassessment from holding day ${condition.holding_day}; maximum ${condition.maximum_holding_day} days. Cutoff: earlier of 15:45 NY or 15 minutes before close; failed conditions can exit sooner.`;
  }
  if (condition.exit_policy && condition.exit_policy !== "fixed-10-v1") {
    return language === "zh" ? "退出日程尚未核实" : "Exit schedule unverified";
  }
  return language === "zh"
    ? `${condition.holding_day} 个持仓交易日 · ${condition.trigger_time_et} NY`
    : `${condition.holding_day} holding days · ${condition.trigger_time_et} NY`;
}
