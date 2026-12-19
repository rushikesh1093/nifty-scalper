"use client";
import { useState } from "react";
import { cn } from "@/lib/utils";
import { useQuery } from "@tanstack/react-query";
import { useDiagnostics } from "@/hooks/useDiagnostics";
import { useRegimeV2 } from "@/hooks/useRegime";
import { http } from "@/lib/http";
import { formatIst } from "@/lib/time";
import { Panel } from "@/components/ui/Panel";
import { DataSurface } from "@/components/ui/DataSurface";
import { Activity, CalendarDays, CircleAlert, Clock } from "lucide-react";

import { CurrentRegimeCard } from "@/components/regime/CurrentRegimeCard";
import { RegimeTimeline } from "@/components/regime/RegimeTimeline";
import { RegimePerformance } from "@/components/regime/RegimePerformance";

type Decision = { stage: string; code: string; count: number };
const human = (key: string) => key.toLowerCase().replaceAll("_", " ").replace(/^./, c => c.toUpperCase());

function DecisionHistory({ today }: { today: string }) {
  const [days, setDays] = useState(7);
  const start = new Date(Date.parse(today + "T00:00:00Z") - (days - 1) * 86400000).toISOString().slice(0, 10);
  const query = useQuery({
    queryKey: ["paper-decisions", "NIFTY", start, today],
    queryFn: async () => (await http.get<{items: Decision[]}>("/analytics/no-trade-decisions/summary", {
      params: { run_id: "PAPER", underlying: "NIFTY", date_from: start, date_to: today },
    })).data,
    refetchInterval: 30000,
  });
  return <Panel title="Decision history" actions={
    <div role="group" aria-label="History range" className="flex gap-1">
      {[1,7,30].map(n => <button key={n} aria-pressed={n === days} onClick={() => setDays(n)}
        className={cn("rounded-md px-2 py-1.5 text-table", days === n ? "bg-accent/15 text-accent" : "text-text-2 hover:bg-surface-2")}>
        {n === 1 ? "Today" : n + " days"}</button>)}
    </div>}>
    <p className="mb-4 flex items-center gap-2 text-table text-text-3"><CalendarDays size={14}/>{start} – {today} · IST</p>
    <DataSurface query={query}>
      {({items}) => {
        const groups = [
          { title: "Signal and entry rejections", stages: ["SIGNAL_GATE","RISK_GATE","SELECTION","SIZING","ENTRY"], color: "bg-yellow" },
          { title: "Skipped checks", stages: ["CYCLE","STRATEGY_GATE"], color: "bg-accent" },
          { title: "Data issues", stages: ["DEGRADATION"], color: "bg-red" },
        ];
        return <div className="space-y-5">
          {groups.map(group => {
            const rows = items.filter(r => group.stages.includes(r.stage)).sort((a,b) => b.count-a.count);
            if (!rows.length && group.title === "Data issues") return null;
            return <section key={group.title}>
              <h3 className="mb-2 font-semibold">{group.title}</h3>
              {rows.length === 0 && <p className="text-table text-text-3">None recorded in this period.</p>}
              {rows.map(r => <div key={r.stage + r.code} title={r.stage + " · " + r.code}
                className="grid grid-cols-[minmax(0,1fr)_25%_48px] items-center gap-3 py-2 text-table sm:grid-cols-[minmax(200px,1fr)_40%_64px]">
                <span className="text-text-2">{human(r.code)} <span className="text-text-3">· {human(r.stage)}</span></span>
                <div className="h-1.5 rounded-full bg-surface-3"><div className={cn("h-full rounded-full", group.color)}
                  style={{ width: (100*r.count/rows[0].count)+"%" }}/></div>
                <span className="text-right font-medium tabular-nums">{r.count.toLocaleString("en-IN")}</span>
              </div>)}
            </section>;
          })}
          <p className="border-t border-border pt-3 text-table text-text-3">Counts include repeated checks on different candles and earlier paper settings. A skipped check does not imply a missed trade.</p>
        </div>;
      }}
    </DataSurface>
  </Panel>;
}

export default function ActivityPage() {
  const diagnostics = useDiagnostics();
  const volatility = useRegimeV2("NIFTY");
  const [expanded, setExpanded] = useState(false);
  return <div className="mx-auto max-w-[1320px] space-y-5 p-3 sm:p-6">
    <div className="flex items-center gap-3">
      <h1 className="text-[23px] font-semibold tracking-tight">Paper activity</h1>
      <span className="rounded-md bg-accent/15 px-2 py-1 text-table font-semibold text-accent">NIFTY</span>
    </div>
    <DataSurface query={diagnostics}>
      {d => {
        const probe = d.underlyings.find(u => u.underlying === "NIFTY");
        const issues = d.blockers.filter(b => !b.underlying || b.underlying === "NIFTY");
        const blocked = issues.some(b => b.severity === "blocking" && b.code !== "MARKET_CLOSED");
        const title = diagnostics.isError ? "Last known status" : blocked ? "Entry blocked" : !d.session_window_open ? "Outside signal hours" : "Signal window open";
        const today = new Date(Date.parse(d.as_of) + 330*60000).toISOString().slice(0,10);
        return <div className="space-y-4">
          <Panel bodyClassName="flex flex-wrap items-center justify-between gap-4">
            <div className="flex items-center gap-3">
              <div className="rounded-xl bg-surface-3 p-3 text-accent">{blocked ? <CircleAlert className="text-yellow"/> : d.session_window_open ? <Activity/> : <Clock/>}</div>
              <div><h2 className="font-semibold text-[16px]">{title}</h2>
                <p className="text-table text-text-2">{d.session_window} · {d.runner_running == null ? "Runner unknown" : d.runner_running ? "Runner on" : "Runner stopped"}</p>
              </div>
            </div>
            <dl className="flex flex-wrap gap-5 sm:gap-10" aria-label="Account totals">
              {([["Signals today",d.signals.today_count],["Entries today",d.positions.today_total],["Open positions",d.positions.open]] as const).map(([label,value]) =>
                <div key={label}><dt className="text-table text-text-3">{label}</dt><dd className="text-xl font-semibold">{value ?? "—"}</dd></div>)}
            </dl>
          </Panel>
          <div className="grid items-start gap-4 lg:grid-cols-[minmax(0,1fr)_380px]">
            <DecisionHistory today={today}/>
            <aside className="space-y-4">
              <Panel title="Current checks" bodyClassName="space-y-3">
                {issues.length === 0 && <p className="text-text-2">No issues reported by diagnostics.</p>}
                {issues.map((b,i) => <div key={i} className="rounded-lg bg-surface-2 p-3">
                  <div className={cn("font-semibold",b.code !== "MARKET_CLOSED" && "text-yellow")}>{human(b.code)}</div>
                  <p className="mt-1 text-table text-text-2">{b.message}</p>
                </div>)}
                <p className="flex justify-between text-table text-text-2">Latest candle <span>{formatIst(probe?.last_candle_at,{withDate:true,seconds:false})} IST</span></p>
              </Panel>
              <Panel title="Volatility filters">
                <DataSurface query={volatility}>
                  {v => <div className="space-y-3">
                    <div className="flex items-center justify-between gap-2"><span>Latest reading</span><strong className="text-accent">{v.v2?.data_ok ? human(v.v2.vol) : "Unavailable"}</strong></div>
                    <p className="text-table text-text-2">EMA RSI skips low volatility and requires normal volatility in the afternoon. Afternoon Continuation accepts low or normal volatility.</p>
                    <p className="text-table text-text-3">{v.regime_gating ? "The full regime filter is enabled." : "Most regime labels are informational. Expiry day and detector failures still block entries."}</p>
                  </div>}
                </DataSurface>
              </Panel>
            </aside>
          </div>
        </div>;
      }}
    </DataSurface>
    <button aria-expanded={expanded} onClick={() => setExpanded(!expanded)} className="text-table font-semibold text-accent">
      {expanded ? "Hide" : "Show"} NIFTY regime history {expanded ? "−" : "+"}
    </button>
    {expanded && <div className="space-y-4">
      <CurrentRegimeCard underlying="NIFTY"/>
      <RegimeTimeline underlying="NIFTY"/>
      <RegimePerformance underlying="NIFTY"/>
    </div>}
  </div>;
}
