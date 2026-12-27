"use client";
import { useEffect, useId, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { AreaChart, Area, LineChart, Line, XAxis, YAxis, CartesianGrid, Tooltip, ResponsiveContainer, ReferenceLine } from "recharts";
import { getDailySnapshots } from "@/lib/tradingApi";
import { http } from "@/lib/http";
import { Coverage, SessionReview, type Sample, type Review } from "./SessionReview";
import { queryKeys } from "@/lib/queryKeys";
import { getChartTheme, type ChartTheme } from "@/lib/chartTheme";
import { formatIst } from "@/lib/time";
import { cn } from "@/lib/utils";
import { PageHeader } from "@/components/ui/PageHeader";
import { Panel } from "@/components/ui/Panel";
import { DataSurface } from "@/components/ui/DataSurface";
import { ChartSkeleton, TableSkeleton } from "@/components/ui/Skeleton";
import { Badge } from "@/components/ui/Badge";
import { PriceText, DeltaText } from "@/components/ui/PriceText";
import type { DailySnapshot } from "@/types/study";

type Underlying = "NIFTY" | "BANKNIFTY";
const DAYS = 22;
const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);
const fixed = (v: unknown, d: number) => (num(v) === null ? "—" : (v as number).toFixed(d));
const isArr = <T,>(d: T[] | unknown): d is T[] => Array.isArray(d);

/** Theme colours come from CSS variables, which only exist in the browser. */
function useTheme(): ChartTheme | null {
  const [theme, setTheme] = useState<ChartTheme | null>(null);
  useEffect(() => setTheme(getChartTheme()), []);
  return theme;
}

function DailyCharts({ daily, theme }: { daily: DailySnapshot[]; theme: ChartTheme }) {
  const rc = theme.recharts, c = theme.color;
  const gid = `close-${useId().replace(/:/g, "")}`;
  const axisX = { dataKey: "date", stroke: rc.axis.stroke, tick: rc.axis.tick, tickLine: false, axisLine: rc.axis.axisLine, tickFormatter: (v: string) => String(v).slice(5), minTickGap: 16 } as const;
  const axisY = { stroke: rc.axis.stroke, tick: rc.axis.tick, tickLine: false, axisLine: false, width: 56 } as const;
  const tip = { contentStyle: rc.tooltip.contentStyle, labelStyle: rc.tooltip.labelStyle, itemStyle: rc.tooltip.itemStyle } as const;
  return (
    <div className="grid grid-cols-1 gap-4 lg:grid-cols-3">
      <div className="lg:col-span-3">
        <div className="mb-1 text-table text-text-2">Daily close and recorded session average</div>
        <div style={{ height: 180 }} role="img" aria-label={`Daily close and session average for ${daily.length} days`}>
          <ResponsiveContainer width="100%" height="100%">
            <AreaChart data={daily} margin={{ top: 4, right: 8, left: 0, bottom: 0 }}>
              <defs>
                <linearGradient id={gid} x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stopColor={c("blue")} stopOpacity={0.25} />
                  <stop offset="100%" stopColor={c("blue")} stopOpacity={0} />
                </linearGradient>
              </defs>
              <CartesianGrid stroke={rc.grid.stroke} strokeDasharray={rc.grid.strokeDasharray} vertical={false} />
              <XAxis {...axisX} />
              <YAxis {...axisY} domain={["auto", "auto"]} />
              <Tooltip {...tip} formatter={v => fixed(v, 2)} />
              <Area type="monotone" dataKey="close" name="Close" stroke={c("blue")} fill={`url(#${gid})`} strokeWidth={2} dot={false} isAnimationActive={false} />
              <Area type="monotone" dataKey="vwap_close" name="Session average" stroke={c("yellow")} fill="none" strokeWidth={1.5} strokeDasharray="4 2" dot={false} isAnimationActive={false} />
            </AreaChart>
          </ResponsiveContainer>
        </div>
      </div>
      {([
        ["ATM PCR (OI)", "pcr_oi", "accent", 1],
        ["India VIX", "vix", "yellow", null],
        ["ATM IV %", "atm_iv", "green", null],
      ] as const).map(([title, key, token, ref]) => (
        <div key={key}>
          <div className="mb-1 text-table text-text-2">{title}</div>
          {daily.every((d) => num(d[key]) === null) ? (
            // Older snapshots lack these fields; say so instead of drawing an empty plot.
            <div style={{ height: 120 }} className="flex items-center justify-center rounded-md border border-dashed border-border text-table text-text-3">
              Not recorded for these {daily.length} days
            </div>
          ) : (
          <div style={{ height: 120 }} role="img" aria-label={`${title} for ${daily.length} days`}>
            <ResponsiveContainer width="100%" height="100%">
              <AreaChart data={daily} margin={{ top: 4, right: 8, left: 0, bottom: 0 }}>
                <CartesianGrid stroke={rc.grid.stroke} strokeDasharray={rc.grid.strokeDasharray} vertical={false} />
                <XAxis {...axisX} />
                <YAxis {...axisY} width={40} domain={["auto", "auto"]} />
                <Tooltip {...tip} formatter={v => fixed(v, key === "pcr_oi" ? 3 : 2)} />
                {ref !== null && <ReferenceLine y={ref} stroke={c("text-3")} strokeDasharray="4 2" />}
                <Area type="monotone" dataKey={key} name={title} stroke={c(token)} fill={c(token, 0.12)} strokeWidth={1.5} dot={false} isAnimationActive={false} />
              </AreaChart>
            </ResponsiveContainer>
          </div>
          )}
        </div>
      ))}
    </div>
  );
}

const TREND_INTENT: Record<string, "positive" | "negative" | "warning"> = { BULLISH: "positive", BEARISH: "negative" };

function DailyTable({ daily, choose }: { daily: DailySnapshot[]; choose: (day: string) => void }) {
  const rows = [...daily].reverse();
  return (
    <div className="-mx-3 -mt-3 max-h-[420px] overflow-auto" data-testid="study-daily-table">
      <table className="data-table">
        <caption className="sr-only">Daily market snapshots, most recent first</caption>
        <thead>
          <tr>
            <th scope="col">Date</th>
            <th scope="col" className="num">Close</th>
            <th scope="col" className="num">Chg %</th>
            <th scope="col">Trend</th>
            <th scope="col" className="num">VIX</th>
            <th scope="col" className="num">ATM PCR</th>
            <th scope="col" className="num">ATM IV</th>
            <th scope="col" className="num">ORB H</th>
            <th scope="col" className="num">ORB L</th>
            <th scope="col" className="num">Session avg</th>
            <th scope="col" className="num">PDH</th>
            <th scope="col" className="num">PDL</th>
            <th scope="col" className="num">DTE</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((d) => (
            <tr key={d.date}>
              <td className="whitespace-nowrap font-mono text-text-1">
                <button type="button" className="underline underline-offset-4" onClick={() => choose(d.date)}>{d.date}</button>
                {[0, 6].includes(new Date(d.date).getUTCDay()) && <span className="ml-2 text-yellow">Weekend</span>}
              </td>
              <td className="num"><PriceText value={num(d.close)} className="text-text-1" /></td>
              <td className="num"><DeltaText value={num(d.change_pct)} suffix="%" /></td>
              <td>{d.trend ? <Badge intent={TREND_INTENT[d.trend] ?? "warning"}>{d.trend}</Badge> : <span className="text-text-3">—</span>}</td>
              <td className="num font-mono">{fixed(d.vix, 2)}</td>
              <td className="num font-mono">{fixed(d.pcr_oi, 3)}</td>
              <td className="num font-mono">{fixed(d.atm_iv, 1)}</td>
              <td className="num"><PriceText value={num(d.orb_high)} /></td>
              <td className="num"><PriceText value={num(d.orb_low)} /></td>
              <td className="num"><PriceText value={num(d.vwap_close)} /></td>
              <td className="num"><PriceText value={num(d.pdh)} /></td>
              <td className="num"><PriceText value={num(d.pdl)} /></td>
              <td className="num font-mono">{num(d.dte) ?? "—"}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function IntradayChart({ rows, theme }: { rows: Sample[]; theme: ChartTheme }) {
  const rc = theme.recharts, c = theme.color;
  const last = rows[rows.length - 1];
  const data = rows.map((r) => ({ ...r, t: formatIst(r.time, { seconds: false }) }));
  return (
    <div className="space-y-3">
      <dl className="grid grid-cols-2 gap-2 sm:grid-cols-5">
        {([
          ["Snapshot spot", <PriceText key="s" value={num(last.spot)} />],
          ["Session mean", <PriceText key="v" value={num(last.mean)} />],
          ["Spot vs mean", <DeltaText key="d" value={num(last.deviation)} suffix="%" />],
          ["ATM straddle", <PriceText key="st" value={num(last.straddle)} />],
          ["ATM PCR · RSI", <span key="p" className="font-mono">{fixed(last.pcr, 3)} · {fixed(last.rsi, 1)}</span>],
        ] as const).map(([label, val]) => (
          <div key={label} className="rounded-md border border-border bg-surface-2 px-2.5 py-2">
            <dt className="text-micro uppercase text-text-3">{label}</dt>
            <dd className="text-body text-text-1">{val}</dd>
          </div>
        ))}
      </dl>
      <div style={{ height: 180 }} role="img" aria-label={`Intraday spot and session mean, ${rows.length} snapshots, last at ${formatIst(last.time, { seconds: false })}`}>
        <ResponsiveContainer width="100%" height="100%">
          <LineChart data={data} margin={{ top: 4, right: 8, left: 0, bottom: 0 }}>
            <CartesianGrid stroke={rc.grid.stroke} strokeDasharray={rc.grid.strokeDasharray} vertical={false} />
            <XAxis dataKey="t" stroke={rc.axis.stroke} tick={rc.axis.tick} tickLine={false} axisLine={rc.axis.axisLine} minTickGap={24} />
            <YAxis stroke={rc.axis.stroke} tick={rc.axis.tick} tickLine={false} axisLine={false} width={56} domain={["auto", "auto"]} />
            <Tooltip formatter={v => fixed(v, 2)} contentStyle={rc.tooltip.contentStyle} labelStyle={rc.tooltip.labelStyle} itemStyle={rc.tooltip.itemStyle} />
            <Line type="monotone" dataKey="spot" name="Spot" stroke={c("blue")} strokeWidth={1.5} dot={false} isAnimationActive={false} />
            <Line type="monotone" dataKey="mean" name="Session mean" stroke={c("yellow")} strokeWidth={1.5} strokeDasharray="4 2" dot={false} isAnimationActive={false} />
          </LineChart>
        </ResponsiveContainer>
      </div>
    </div>
  );
}

export default function StudyPage() {
  const [underlying, setUnderlying] = useState<Underlying>("NIFTY");
  const theme = useTheme();

  const [today, setToday] = useState("");
  const [selected, selectDay] = useState("");
  useEffect(() => {
    const update = () => setToday(new Date(Date.now() + 330 * 60000).toISOString().slice(0, 10));
    update();
    const timer = setInterval(update, 30000);
    return () => clearInterval(timer);
  }, []);
  const day = selected || today;
  const daily = useQuery({
    queryKey: queryKeys.studyDaily(underlying, DAYS),
    queryFn: () => getDailySnapshots(underlying, DAYS),
    refetchInterval: 60_000,
  });
  const review = useQuery({
    queryKey: ["study", "session", underlying, day],
    enabled: !!day && day <= today,
    queryFn: () => http.get<Review>("/trading/market-study/session", {
      params: { underlying, date: day },
    }).then(response => response.data),
    refetchInterval: day === today ? 60000 : false,
    staleTime: day === today ? 30000 : 300000,
    refetchOnWindowFocus: false,
  });

  const dailyEmpty = (d: DailySnapshot[]) => !isArr(d) || d.length === 0;

  return (
    <div className="mx-auto max-w-[2400px] space-y-4 p-4">
      <PageHeader
        title="Market study"
        description={`Review ${underlying} in IST · Historical research only · No order controls.`}
        actions={
          <div role="group" aria-label="Underlying" className="inline-flex rounded-lg border border-border bg-surface-2 p-0.5">
            {(["NIFTY", "BANKNIFTY"] as const).map((u) => (
              <button
                key={u}
                type="button"
                aria-pressed={underlying === u}
                onClick={() => setUnderlying(u)}
                className={cn("h-7 rounded-md px-3 text-table font-semibold", underlying === u ? "bg-accent/30 text-text-1" : "text-text-2 hover:text-text-1")}
              >
                {u}
              </button>
            ))}
          </div>
        }
      />

      <div id="session-review" className="flex scroll-mt-24 flex-wrap items-center gap-3 text-table">
        <label className="flex items-center gap-2">Session
          <input type="date" className="rounded-md border border-border bg-surface-2 px-3 py-2"
            value={day} max={today} onChange={e => selectDay(e.target.value)} />
        </label>
        <button type="button" className="rounded-md border border-border px-3 py-2" onClick={() => selectDay("")}>Today</button>
        {daily.data?.length ? <button type="button" className="rounded-md border border-border px-3 py-2"
          onClick={() => selectDay(daily.data[daily.data.length - 1].date)}>Latest daily record</button> : null}
        <span className="text-text-2">{underlying} · {day} · IST</span>
      </div>
      {day > today ? <p>Choose a date through today in India.</p> :
        <DataSurface key={underlying + day} query={review} hideFreshness skeleton={<ChartSkeleton height={240} />}
          isEmpty={d => !d.snapshots.length && !d.trades.length && d.missing.length === d.expected}
          emptyTitle="No session data recorded"
          emptyHint="Choose Latest daily record or another date. If you expected trading activity, check the collector and exchange calendar.">
          {data => <div className="space-y-4">
            <Panel title="Session coverage" meta={<Badge intent="neutral">{data.snapshots.length} snapshots</Badge>}>
              <Coverage data={data} />
            </Panel>
            <SessionReview data={data}/>
            {data.snapshots.length > 0 && <Panel title="Intraday spot and session mean"
              meta={<Badge intent="neutral">Last snapshot {formatIst(data.snapshots[data.snapshots.length-1].time)}</Badge>}>
              <p className="mb-3 text-table text-text-2">Spot is sampled at the time shown. The daily close comes from the final one-minute candle and can differ.</p>
              {theme ? <IntradayChart rows={data.snapshots} theme={theme} /> : <ChartSkeleton height={240} />}
            </Panel>}
          </div>}
        </DataSurface>}
      <p className="text-table text-text-2">Daily history covers the latest {DAYS} calendar days independently of the session selected above. A dash means unavailable. Select a date in the summary to review it.</p>
      <Panel title="Daily trends" meta={daily.data && isArr(daily.data) ? <Badge intent="neutral">{daily.data.length} days</Badge> : undefined}>
        <DataSurface
          query={daily}
          isEmpty={dailyEmpty}
          emptyTitle="No daily snapshots yet"
          emptyHint="The study collector writes one snapshot per trading day after the close."
          skeleton={<ChartSkeleton height={330} />}
        >
          {(d) => <div className="space-y-3">
            <p className="text-table text-text-2">
              Daily records with VIX {d.filter(r => r.vix != null).length}/{d.length} ·
              ATM IV {d.filter(r => r.atm_iv != null).length}/{d.length} ·
              ATM PCR {d.filter(r => r.pcr_oi != null).length}/{d.length}.
              Intraday values are reported separately.
            </p>
            {theme ? <DailyCharts daily={d} theme={theme} /> : <ChartSkeleton height={330} />}
          </div>}
        </DataSurface>
      </Panel>

      <Panel title="Daily summary" bodyClassName="p-3">
        <DataSurface
          query={daily}
          isEmpty={dailyEmpty}
          emptyTitle="No daily snapshots yet"
          emptyHint="Rows appear after the first collected trading day."
          skeleton={<TableSkeleton rows={6} cols={13} />}
          hideFreshness
        >
          {(d) => <DailyTable daily={d} choose={date => {
            selectDay(date);
            document.getElementById("session-review")?.scrollIntoView();
          }} />}
        </DataSurface>
      </Panel>
    </div>
  );
}
