"use client";
import { useRef, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { getDailyStats, getConfig } from "@/lib/tradingApi";
import { queryKeys } from "@/lib/queryKeys";
import { cn } from "@/lib/utils";
import { useHydrated } from "@/hooks/useHydrated";
import { useDiagnostics } from "@/hooks/useDiagnostics";
import { PAPER_STRATEGIES } from "@/components/trading/strategyMeta";
import { Activity, Settings2, ShieldCheck, CalendarClock, ArrowRight } from "lucide-react";
import { Panel } from "@/components/ui/Panel";
import { DataSurface } from "@/components/ui/DataSurface";
import { StatTile } from "@/components/ui/StatTile";
import { DeltaText } from "@/components/ui/PriceText";


import { StrategyPanel } from "@/components/trading/StrategyPanel";
import { SignalsPanel } from "@/components/trading/SignalsPanel";
import { SignalDiagnosticsPanel, type DeskSidebarTab } from "@/components/trading/SignalDiagnosticsPanel";
import { PositionsTable } from "@/components/trading/PositionsTable";
import { PnLChart } from "@/components/trading/PnLChart";
import { CapitalWidget } from "@/components/trading/CapitalWidget";
import { RiskRules } from "@/components/trading/RiskRules";
import { OptionSelectorWidget } from "@/components/trading/OptionSelectorWidget";
import { DownloadPdfButton } from "@/components/trading/DownloadPdfButton";
import { StrategyEvidencePanel } from "@/components/trading/StrategyEvidencePanel";

const SIDEBAR_TABS: { key: DeskSidebarTab; label: string }[] = [
  { key: "capital",    label: "Capital & sizing" },
  { key: "strategies", label: "Strategies" },
  { key: "selector",   label: "Option selector" },
];

// One placeholder per DeskStats tile, keyed by the tile it stands in for.
const STAT_TILE_KEYS = ["pnl", "trades", "win-rate", "open-positions", "available"] as const;

function StatTilesSkeleton() {
  return (
    <div role="status" aria-live="polite" className="grid grid-cols-2 gap-2 md:grid-cols-5">
      <span className="sr-only">Loading daily stats…</span>
      {STAT_TILE_KEYS.map((k) => <div key={k} aria-hidden="true" className="shimmer h-[66px] rounded-lg" />)}
    </div>
  );
}

/** Today's desk numbers. Rendered only from a successful /trading/stats response — never zero-filled. */
function DeskStats() {
  const query = useQuery({ queryKey: queryKeys.stats, queryFn: getDailyStats, refetchInterval: 8_000 });
  return (
    <DataSurface query={query} skeleton={<StatTilesSkeleton />} hideFreshness>
      {(s) => {
        const pnl = typeof s.total_pnl === "number" ? s.total_pnl : null;
        return (
          <div className="space-y-2">
            <div className="desk-stats grid grid-cols-2 md:grid-cols-5" aria-live="polite" aria-label="Today's trading stats">
              <StatTile
                className="col-span-2 md:col-span-1" label="Today’s P&L"
                value={<DeltaText value={pnl} prefix="₹" decimals={0} />}
                intent={pnl == null || pnl === 0 ? "neutral" : pnl > 0 ? "positive" : "negative"}
              />
              <StatTile label="Trades" value={s.total_trades ?? "—"} />
              <StatTile label="Win rate" value={!s.total_trades || s.win_rate == null ? "—" : `${s.win_rate}%`} />
              <StatTile label="Open positions" value={s.open_positions ?? "—"} />
              <StatTile
                label="Available"
                value={typeof s.available === "number" ? `₹${Math.round(s.available).toLocaleString("en-IN")}` : "—"}
                hint={typeof s.trade_amount === "number" ? `per trade ₹${Math.round(s.trade_amount).toLocaleString("en-IN")}` : undefined}
              />
            </div>
            {s.circuit_breaker_triggered && (
              <div role="alert" className="rounded-md border border-red/40 bg-red/10 px-3 py-2 text-table font-semibold text-red">
                Circuit breaker tripped{s.circuit_reason ? ` — ${s.circuit_reason}` : ""}
              </div>
            )}
          </div>
        );
      }}
    </DataSurface>
  );
}

// Keep entry windows aligned with the paper-only rules in pair_confirmation.py and replacements.py.
const windows: Record<string, { periods: [string, string][]; color: string; exit: string }> = {
  EMA_RSI_PULLBACK_15M: { periods: [["09:30", "11:30"], ["12:15", "14:15"]], color: "#9b9eff", exit: "5m Supertrend trail" },
  MOMENTUM_BURST: { periods: [["12:15", "13:30"]], color: "#39d5b0", exit: "Stop to entry at +1R · 2.5R target" },
  AFTERNOON_CONTINUATION: { periods: [["12:20", "14:15"]], color: "#f3b86b", exit: "First trade only · ₹1,200 risk cap" },
};

function offset(time: string) {
  const [hours, minutes] = time.split(":").map(Number);
  return (hours * 60 + minutes - 555) / 375 * 100;
}

const pages = ["Overview", "Performance", "Diagnostics", "Settings"] as const;
type DeskPage = typeof pages[number];

export default function TradingPage() {
  const [page, setPage] = useState<DeskPage>("Overview");
  const { data: cfg, isError } = useQuery({ queryKey: queryKeys.config, queryFn: getConfig, refetchInterval: 15000 });
  const hydrated = useHydrated();
  const diag = useDiagnostics();
  const diagnostics = hydrated ? diag.data : undefined;
  const enabled = PAPER_STRATEGIES.filter(s => cfg?.strategy_flags?.[s.key]);
  const trio = cfg?.params?.resolved?.forward_trio === true;
  const blocked = diagnostics?.blockers.find(b => b.severity === "blocking" && b.code !== "MARKET_CLOSED");
  const issue = isError || (hydrated && diag.isError) ? "Status unavailable" : cfg?.trading_halted ? "Trading halted" :
    cfg?.study_phase ? "Study mode" : diagnostics?.runner_running === false ? "Runner stopped" : blocked?.message;
  const runner = diagnostics?.runner_running;
  const [tab, setTab] = useState<DeskSidebarTab>("strategies");
  const tabRefs = useRef<Record<DeskSidebarTab, HTMLButtonElement | null>>({ capital: null, strategies: null, selector: null });

  // Diagnostics remedy links land here: switch the tab and move focus to it.
  const openTab = (t: DeskSidebarTab) => {
    setPage("Settings");
    setTab(t);
    requestAnimationFrame(() => {
      const el = tabRefs.current[t];
      el?.scrollIntoView({ block: "nearest", behavior: "smooth" });
      el?.focus({ preventScroll: true });
    });
  };

  const onTabKey = (e: React.KeyboardEvent, i: number) => {
    if (e.key !== "ArrowRight" && e.key !== "ArrowLeft" && e.key !== "Home" && e.key !== "End") return;
    e.preventDefault();
    const last = SIDEBAR_TABS.length - 1;
    const next = e.key === "Home" ? 0 : e.key === "End" ? last : e.key === "ArrowRight" ? (i === last ? 0 : i + 1) : (i === 0 ? last : i - 1);
    openTab(SIDEBAR_TABS[next].key);
  };

  return (
    <div className="mx-auto max-w-[1480px] space-y-4 p-3 sm:p-5 lg:p-7">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-3">
          <h1 className="text-[26px] font-semibold tracking-tight">Trading desk</h1>
          <span className={cn("rounded-md px-2.5 py-1 text-table font-semibold",
            cfg?.mode === "PAPER" ? "bg-accent/15 text-accent" : "bg-red/10 text-red")}>{cfg?.mode ?? "…"}</span>
        </div>
        <button onClick={() => setPage("Diagnostics")} className={cn("flex items-center gap-2 rounded-lg border border-border bg-surface px-3 py-2 text-table hover:border-accent/60", issue ? "text-yellow" : "text-text-2")}>
          <Activity size={16} className={issue ? "text-yellow" : runner ? "text-green" : ""} />
          {issue || (runner ? "Runner on" : "Checking runner…")}
          {!issue && diagnostics && !diagnostics.session_window_open && " · Outside signal hours"}
        </button>
      </div>
      <DeskStats />
      <div className="desk-pages flex border-b border-border" role="group" aria-label="Trading views">
        {pages.map(p => <button key={p} aria-pressed={p === page} onClick={() => setPage(p)}
          className="flex items-center gap-2">{p === "Settings" && <Settings2 size={15} className="hidden sm:block" />}{p}</button>)}
      </div>
      {page === "Overview" && <>
        <div className="grid gap-4 lg:grid-cols-[minmax(0,1fr)_300px]">
          <Panel title="Enabled strategies" meta={<span className="text-table text-text-3">{cfg ? enabled.length : "—"}</span>}
            actions={<button className="flex items-center gap-1 text-table font-medium text-accent" onClick={() => openTab("strategies")}>Manage <ArrowRight size={14} /></button>}>
            {isError ? "Configuration unavailable" : !cfg ? "Loading strategies…" : !enabled.length ? "No strategies enabled" :
              <div className="space-y-4">
                {trio && <div className="flex items-center gap-2 text-table text-text-2"><CalendarClock size={15} /> NIFTY entry windows · IST</div>}
                {enabled.map(s => {
                  const rule = trio ? windows[s.key] : undefined;
                  return <div key={s.key} className="grid items-center gap-2 sm:grid-cols-[245px_minmax(0,1fr)]">
                    <div className="flex gap-2">
                      <span className="my-1 w-[3px] shrink-0 rounded" style={{ background: rule?.color ?? "var(--accent)" }} />
                      <div><p className="font-semibold">{s.label}</p><p className="text-table text-text-3">{rule?.exit ?? s.edge}</p></div>
                    </div>
                    {rule && <div>
                      <div className="mb-1.5 text-table tabular-nums text-text-2">{rule.periods.map(a => a.join("–")).join("  ·  ")}</div>
                      <div aria-hidden className="relative h-2 rounded-full bg-surface-3">
                        {rule.periods.map(([start,end]) => <span key={start} className="absolute inset-y-0 rounded-full"
                          style={{left: offset(start)+"%", width: (offset(end)-offset(start))+"%", background:rule.color}} />)}
                      </div>
                    </div>}
                  </div>
                })}
              </div>}
          </Panel>
          <Panel title="Risk limits" meta={<ShieldCheck size={16} className="text-green" />}
            actions={<button className="text-table text-accent" onClick={() => openTab("capital")}>Details</button>}>
            <dl className="space-y-3">
              {[
                ["Daily loss limit", cfg && "₹"+cfg.max_daily_loss.toLocaleString("en-IN")],
                ["Trades today", cfg && cfg.daily_trades_count+" / "+cfg.max_trades_per_day],
                ["Max open positions", cfg?.max_open_positions],
                ["Lots per trade", cfg?.max_lots_per_trade],
                ["Square-off", cfg && cfg.square_off_time.slice(0,5)+" IST"],
              ].map(([label,value]) => <div key={label} className="flex justify-between gap-2"><dt className="text-text-2">{label}</dt><dd className="font-medium tabular-nums">{value ?? "—"}</dd></div>)}
            </dl>
          </Panel>
        </div>
        <PositionsTable />
      </>}
      <div hidden={page !== "Overview"}><SignalsPanel /></div>
      {page === "Diagnostics" && <SignalDiagnosticsPanel onNavigate={openTab} />}
      {page === "Performance" && <div className="space-y-4">
        <p className="text-table text-text-2">Paper history can include earlier strategy versions. Strategy evidence uses the current rule dates.</p>
        <PnLChart />
        <Panel title="Trade report"><DownloadPdfButton /></Panel>
        <StrategyEvidencePanel />
      </div>}
      {page === "Settings" && <div className="mx-auto max-w-3xl">
          <section aria-label="Desk settings" className="panel">
            <div role="tablist" aria-label="Desk settings" className="flex border-b border-border">
              {SIDEBAR_TABS.map((t, i) => (
                <button
                  key={t.key}
                  ref={(el) => { tabRefs.current[t.key] = el; }}
                  id={`desk-tab-${t.key}`}
                  type="button"
                  role="tab"
                  aria-selected={tab === t.key}
                  aria-controls={tab === t.key ? `desk-panel-${t.key}` : undefined}
                  onClick={() => setTab(t.key)}
                  onKeyDown={(e) => onTabKey(e, i)}
                  className={cn(
                    "relative flex-1 py-2.5 text-table font-semibold",
                    tab === t.key ? "text-text-1" : "text-text-2 hover:text-text-1",
                  )}
                >
                  {t.label}
                  {tab === t.key && <span aria-hidden="true" className="absolute inset-x-0 bottom-0 h-0.5 bg-accent" />}
                </button>
              ))}
            </div>
            <div id={`desk-panel-${tab}`} role="tabpanel" aria-labelledby={`desk-tab-${tab}`} className="p-4">
              {tab === "capital" && (
                <div className="space-y-4">
                  <CapitalWidget />
                  <RiskRules />
                </div>
              )}
              {tab === "strategies" && <StrategyPanel />}
              {tab === "selector" && <OptionSelectorWidget />}
            </div>
          </section>
      </div>}
    </div>
  );
}
