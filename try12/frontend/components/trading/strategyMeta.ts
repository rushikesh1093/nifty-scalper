type Strategy = { key: string; label: string; edge: string; experiment?: boolean };

export const PAPER_STRATEGIES: Strategy[] = [
  { key: "MOMENTUM_BURST", label: "5m Momentum Burst", edge: "3 strong candles, EMA 20, ATR > 15" },
  { key: "EMA_RSI_PULLBACK_15M", label: "15m EMA + RSI Pullback", edge: "15m EMA 9/21 trend, RSI 40–50 dip" },
  { key: "FIRST_CANDLE_BREAKOUT", label: "9:15 Candle Breakout", edge: "5m close beyond the 9:15 candle ±10" },
  { key: "CPR_VWAP", label: "Narrow CPR + VWAP", edge: "5m break of a narrow CPR with VWAP, puts" },
  { key: "AFTERNOON_CONTINUATION", label: "Afternoon Continuation", experiment: true,
    edge: "Put on a break below a tight afternoon range · Stop or square-off" },
  { key: "FAILED_GAP_DOWN", label: "Failed Gap Down", experiment: true,
    edge: "Call on recovery above the previous low after a gap down · Stop, 2R or square-off" },
  { key: "LOWER_HIGH", label: "Lower High", experiment: true,
    edge: "Put when support breaks after a weak bounce · Stop or square-off" },
  { key: "PRIOR_CLOSE_LOSS", label: "Prior Close Loss", experiment: true,
    edge: "Put when a higher open reverses below the previous close · Stop or square-off" },
];

// Retain the original labels for historical signals and positions.
export const STRATEGY_META = [
  ...PAPER_STRATEGIES,
  { key: "VWAP_EMA_PULLBACK", label: "VWAP + EMA Pullback",      edge: "3m trend pullback to EMA 9/21" },
  { key: "ORB_BREAKOUT",      label: "Opening Range Breakout",   edge: "5m close beyond 9:15-9:30 range" },
  { key: "SUPERTREND_EMA",    label: "Supertrend + EMA 5/13",    edge: "1m momentum flip, ADX > 20" },
  { key: "PIVOT_BOUNCE",          label: "Pivot Point Bounce",     edge: "3m bounce at PP / R1 / S1" },
];
