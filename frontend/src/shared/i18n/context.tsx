import { createContext, useContext, useEffect, useState, type ReactNode } from "react";

type Language = "en" | "zh";
const copy = {
  en: {
    navOverview: "Overview", navPositions: "Positions", navResearch: "Research", navDaily: "Daily",
    savedPlans: "With saved Paper plans", entryOrders: "With broker entry observations", entryFills: "With entry fill evidence",
    eventExit: "Mandatory event exit", eventDueUnknown: "Current event due state not recorded",
    funnel: "Research funnel", funnelNote: "Distinct symbols in one verified signal batch. Saved plans, broker order observations and fill evidence are separate stages; they do not establish current execution approval or real-account suitability.",
    evaluated: "Evaluated", qualified: "Research qualified", capacitySkipped: "Capacity skipped", activeWindows: "Unexpired windows",
    systemContext: "System observations", observationNotHealth: "Latest persisted evidence only. Process health and last-attempt times are unknown; an old report alone does not establish a service failure.",
    systemUnavailable: "System evidence could not be read. Active alerts may be unavailable.", frozenStrategy: "Paper strategy is frozen.", activeAlerts: "active circuit-breaker alerts",
    assessment: "Runtime assessment", pastAssessment: "past or unavailable evidence",
    BROKER_CHECKPOINT: "Broker observation", SAVED_REPORT: "Saved AI report", STRATEGY_ASSESSMENT: "Strategy assessment",
    analysis: "AI observations", daily: "Daily reviews", originalReport: "Original text · language not recorded",
    historicalReport: "Saved Paper research at its evidence cutoff. Historical observations are not current trading instructions.",
    reportCreated: "Generated", evidenceCutoff: "Evidence through", noReports: "No saved reports yet.", reportNotFound: "No saved report for this session.",
    sourceEvidence: "Source evidence", reportEvidence: "Report hash",
    paper_activity_summary: "Paper activity", strategy_observations: "Strategy observations", risk_observations: "Risks",
    data_quality_observations: "Data quality", next_review_actions: "Next review", strategy_change_rationale: "Strategy review rationale", candidate_notes: "Candidate observations",
    cash: "Paper cash", nextCondition: "Next reference", pricePosition: "Price levels · not a progress indicator",
    brokerMark: "Broker mark", brokerMarkNote: "Recorded broker valuation; underlying quote time is unavailable. P&L is market value less quantity × cost. This is not a live quote.",
    filled: "Filled",
    quantity: "Shares", cost: "Average cost", lastPricePnl: "Price / unrealized P&L",
    strategyState: "Strategy state", actualProtection: "Observed stop orders",
    holding: "Initial protection", runner: "Runner", exitPending: "Exit pending",
    transitionPending: "Transition pending", covered: "Quantity covered", partial: "Partially covered",
    noStop: "No stop observed", coverageConflict: "Excess stop quantity",
    initialStop: "Initial stop", partialProfit: "Partial take profit", trailingStop: "Runner stop",
    timeExit: "Time exit", holdingDays: "holding days", shares: "shares", completed: "Completed",
    priceMissing: "Current price and unrealized P&L have not been recorded. Values are unavailable.",
    planUnverified: "A unique, matching strategy lifecycle could not be verified for this holding.",
    conditionReference: "Conditions from the matched Paper strategy. Event exits also apply; this is not an exhaustive exit schedule.",
    protectionReference: "Stop-market quantities at the stated observation time. A strategy condition does not prove an order is active or guarantee a fill price.",
    positionsUnavailable: "Holdings could not be verified. This does not mean the account is empty.",
    stalePositions: "Past observation — these holdings and orders may have changed.",
    reconciliationMismatch: "The latest account reconciliation has a mismatch. Strategy association is withheld.",
    attentionPositions: "positions need attention or verification (including rows not shown here).",
    emptyPositions: "No holdings in this complete account observation.", observedAt: "Observed",
    paperOnly: "Alpaca Paper · no real-account authority", accountObservation: "Account observation",

    overview: "Overview", opportunities: "Opportunities", private: "Private workspace",
    readOnly: "Read only", language: "切换到中文", guidance: "Investment guidance",
    guidanceNote: "For decisions in your real account", notAssessed: "Not assessed yet",
    guidanceBody: "Real-account suitability has not been assessed. Paper signals remain research references; no real-account buy or sell recommendation is available.",
    research: "Conditional research", researchNote: "Setups to watch, with their entry and exit conditions.",
    positions: "Paper positions", positionsNote: "Account facts, strategy judgments and actual protection, together.",
    paperEquity: "Paper equity", openPositions: "Open positions", candidates: "Research candidates",
    pending: "Not connected", loading: "Loading…", failed: "Data is temporarily unavailable",
    failedBody: "We could not verify the current data. This does not mean there are no opportunities.",
    login: "Please verify your access again", loginBody: "Automatic updates are paused. Reload this page after verifying your access.",
    empty: "No candidates in the verified batch", emptyBody: "The current batch was checked and contains no research opportunities.",
    symbol: "Symbol", entry: "Entry range", stop: "Initial stop", state: "Window status", until: "Valid until · New York",
    all: "View all", back: "Back to overview", details: "Conditions & evidence", reason: "Research rationale",
    exit: "Exit conditions", windows: "Entry windows · New York", checked: "Source checked",
    priceUnchecked: "Latest price not checked", signalDate: "Signal session", strategy: "Strategy",
    noPrice: "Entry levels are strategy conditions. They are not a current quote or an instruction to place an order.",
    UPCOMING: "Upcoming window", WINDOW_OPEN_PRICE_UNCHECKED: "Window open · price unchecked",
    BETWEEN_SESSIONS: "Between windows", EXPIRED: "Expired", UNVERIFIED: "Unverified",
    currentCheck: "Awaiting current verification", page: "Page", previous: "Previous", next: "Next",
    footer: "Prices in USD · Trading windows in New York time",
    notFound: "This page does not exist", batch: "Batch", sourceLanguage: "Original analysis language",
  },
  zh: {
    navOverview: "概览", navPositions: "持仓", navResearch: "研究", navDaily: "回顾",
    savedPlans: "有已保存 Paper 计划", entryOrders: "有券商进场订单观测", entryFills: "有进场成交证据",
    eventExit: "强制事件退出", eventDueUnknown: "来源未记录当前是否触发",
    funnel: "研究漏斗", funnelNote: "按同一已核验批次的标的计数。已保存计划、券商订单观测与成交证据是独立阶段，不代表当前执行批准或真实账户适用性。",
    evaluated: "已评估", qualified: "研究合格", capacitySkipped: "容量不足跳过", activeWindows: "尚未到期窗口",
    systemContext: "系统观测", observationNotHealth: "仅展示最近持久化的证据。进程健康与最近尝试时间未知，旧报告本身不能证明服务故障。",
    systemUnavailable: "暂时无法读取系统证据，当前异常可能无法展示。", frozenStrategy: "Paper 策略已冻结。", activeAlerts: "项当前熔断异常",
    assessment: "运行评估", pastAssessment: "历史或缺失证据",
    BROKER_CHECKPOINT: "券商观测", SAVED_REPORT: "已保存 AI 报告", STRATEGY_ASSESSMENT: "策略评估",
    analysis: "AI 观察", daily: "每日回顾", originalReport: "保留原文 · 来源未记录语言",
    historicalReport: "这是证据截止时保存的 Paper 研究，历史观察不代表当前交易指令。",
    reportCreated: "生成时间", evidenceCutoff: "证据截止", noReports: "尚无已保存的报告。", reportNotFound: "这个交易日没有对应的已保存报告。",
    sourceEvidence: "来源证据", reportEvidence: "报告哈希",
    paper_activity_summary: "Paper 活动", strategy_observations: "策略观察", risk_observations: "风险",
    data_quality_observations: "数据质量", next_review_actions: "下次复核", strategy_change_rationale: "策略复核理由", candidate_notes: "候选观察",
    cash: "Paper 现金", nextCondition: "下一项参考条件", pricePosition: "价格位置 · 不表示完成进度",
    brokerMark: "券商估值价", brokerMarkNote: "已记录的券商估值，底层报价时间未知。浮盈亏按市值减股数 × 成本计算，不是实时报价。",
    filled: "已成交",
    quantity: "股数", cost: "平均成本", lastPricePnl: "现价 / 浮盈亏",
    strategyState: "策略状态", actualProtection: "已观察到的止损订单",
    holding: "初始保护阶段", runner: "剩余仓位管理", exitPending: "等待退出",
    transitionPending: "等待状态确认", covered: "数量已覆盖", partial: "部分覆盖",
    noStop: "未观察到止损单", coverageConflict: "止损数量超出持仓",
    initialStop: "初始止损", partialProfit: "部分止盈", trailingStop: "剩余仓位止损",
    timeExit: "时间退出", holdingDays: "个持仓交易日", shares: "股", completed: "已完成",
    priceMissing: "后台尚未记录可靠的持仓现价和浮盈亏，暂不显示数值。",
    planUnverified: "暂未核验出与这笔持仓唯一匹配的策略退出状态。",
    conditionReference: "条件来自对应的 Paper 策略。事件退出等规则也可能适用，这不是完整的退出时间表。",
    protectionReference: "数量来自所示观察时间的止损市价单。策略条件不等于订单已生效，也不保证实际成交价格。",
    positionsUnavailable: "暂时无法核验持仓，这不代表账户没有持仓。",
    stalePositions: "这是过去的观测，持仓和订单可能已经发生变化。",
    reconciliationMismatch: "最近一次账户核对存在差异，暂不展示未经核验的策略关联。",
    attentionPositions: "笔持仓需要关注或核验（包含此处未展示的行）。",
    emptyPositions: "这次完整账户观测中没有持仓。", observedAt: "观察时间",
    paperOnly: "Alpaca Paper · 不用于真实账户执行", accountObservation: "账户观测",

    overview: "投资概览", opportunities: "研究机会", private: "私人工作台",
    readOnly: "只读", language: "Switch to English", guidance: "投资建议",
    guidanceNote: "用于你真实账户的投资决策", notAssessed: "尚未评估",
    guidanceBody: "目前尚未评估真实账户的适用条件。Paper 信号仍是研究参考，暂没有可用于真实账户的买入或卖出建议。",
    research: "候选机会", researchNote: "值得关注的标的，以及对应的进场与退出条件。",
    positions: "Paper 持仓", positionsNote: "一起查看账户事实、策略判断和实际保护。",
    paperEquity: "Paper 账户净值", openPositions: "当前持仓", candidates: "研究候选",
    pending: "尚未接入", loading: "正在读取…", failed: "暂时无法获取数据",
    failedBody: "当前数据未能完成核验，这不代表没有候选机会。",
    login: "请重新验证访问权限", loginBody: "自动更新已暂停。完成验证后，请重新载入页面。",
    empty: "本批次没有候选机会", emptyBody: "当前批次已完成核验，没有符合研究条件的候选。",
    symbol: "标的", entry: "进场区间", stop: "初始止损", state: "窗口状态", until: "有效期至 · 纽约时间",
    all: "查看全部", back: "返回概览", details: "条件与依据", reason: "研究理由",
    exit: "退出条件", windows: "进场窗口 · 纽约时间", checked: "来源核验于",
    priceUnchecked: "尚未核验最新价格", signalDate: "信号交易日", strategy: "策略",
    noPrice: "进场价格是策略条件，不是当前报价，也不表示应该立即下单。",
    UPCOMING: "等待窗口", WINDOW_OPEN_PRICE_UNCHECKED: "窗口开放 · 价格待核验",
    BETWEEN_SESSIONS: "窗口间歇", EXPIRED: "已过期", UNVERIFIED: "未核验",
    currentCheck: "等待重新核验", page: "页", previous: "上一页", next: "下一页",
    footer: "价格单位 USD · 交易窗口使用纽约时间",
    notFound: "页面不存在", batch: "批次", sourceLanguage: "分析原文",
  },
};
type Key = keyof typeof copy.en;
const Context = createContext<{ language: Language; toggle: () => void; t: (key: Key) => string } | null>(null);

export function LanguageProvider({ children }: { children: ReactNode }) {
  const [language, setLanguage] = useState<Language>(() => {
    try { const saved = localStorage.getItem("swing-language"); if (saved === "en" || saved === "zh") return saved; } catch { /* preferences are optional */ }
    return navigator.language.startsWith("zh") ? "zh" : "en";
  });
  useEffect(() => {
    document.documentElement.lang = language === "zh" ? "zh-CN" : "en";
    try { localStorage.setItem("swing-language", language); } catch { /* private browsing */ }
  }, [language]);
  return <Context.Provider value={{ language, toggle: () => setLanguage(v => v === "en" ? "zh" : "en"), t: key => copy[language][key] }}>{children}</Context.Provider>;
}
export function useLanguage() {
  const value = useContext(Context);
  if (!value) throw new Error("LanguageProvider missing");
  return value;
}
