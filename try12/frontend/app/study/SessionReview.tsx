import { formatIst } from "@/lib/time";
import { Badge } from "@/components/ui/Badge";
import { Panel } from "@/components/ui/Panel";

export interface Sample {
  time: string;
  spot: number | null;
  unavailable?: Record<string, string> | null;
  mean: number | null;
  deviation: number | null;
  pcr: number | null;
  rsi: number | null;
  vix: number | null;
  ce_iv: number | null;
  pe_iv: number | null;
  atm: number | null;
  straddle: number | null;
}

interface Trap {
  kind: "Bull" | "Bear";
  at: string;
  confirmed: string;
  level: number;
  breakout: number;
  reversal: number;
  quality: "observed" | "gap" | "unchecked";
}

interface Trade {
  id: number;
  strategy: string | null;
  symbol: string;
  entry: string;
  exit: string | null;
  entry_reference: number;
  exit_reference: number | null;
  execution: {
    actual_entry: number | null; actual_exit: number | null; quantity: number | null;
    partial_exit_qty: number | null; partial_exit_price: number | null;
    gross_pnl: number | null; brokerage: number | null; statutory_charges: number | null;
    computed_net: number | null; difference: number | null; reconciled: boolean | null;
  };
  net: number | null;
  reason: string | null;
  fill: string | null;
  source: string | null;
  before: Sample | null;
  event: Trap | null;
}

export interface Review {
  day: string;
  expected: number;
  session_mean: number | null;
  snapshots: Sample[];
  missing: string[];
  gaps: { start: string; end: string }[] | null;
  trades: Trade[];
  events: Trap[];
}

const fmt = (v: number | null) => v == null ? "—" : v.toFixed(2);
const clock = (s: string) => formatIst(s, { seconds: false });

function Evidence({ event }: { event: Trap }) {
  if (event.quality === "gap") return <Badge intent="warning">Receipt gap</Badge>;
  if (event.quality === "unchecked") return <Badge intent="neutral">Ticks unchecked</Badge>;
  return <Badge intent="neutral">No gap ≥10s</Badge>;
}

export function Coverage({ data }: { data: Review }) {
  const { snapshots, expected, missing, gaps } = data;
  const counts = [
    ["Closed minutes", `${expected - missing.length}/${expected}`],
    ["Session mean", fmt(data.session_mean)],
    ["ATM PCR", snapshots.filter(s => s.pcr != null).length],
    ["India VIX", snapshots.filter(s => s.vix != null).length],
    ["Both ATM IVs", snapshots.filter(s => s.ce_iv != null && s.pe_iv != null).length],
  ] as const;
  return <div className="space-y-3 text-table">
    <dl className="grid grid-cols-2 gap-2 sm:grid-cols-5">
      {counts.map(([name, value]) => <div key={name} className="rounded-md bg-surface-2 p-3">
        <dt className="text-text-2">{name}</dt>
        <dd className="font-mono text-text-1">{typeof value === "number" ? (snapshots.length ? `${value}/${snapshots.length}` : "—") : value}</dd>
      </div>)}
    </dl>
    <p className="text-text-2">The session mean uses equal weights for each closed minute’s typical price (high, low and close averaged). Index spot has no traded volume. ATM PCR uses put and call open interest at the current ATM strike only.</p>
    {missing.length > 0 && <details className="text-yellow"><summary>{missing.length} missing or invalid minutes. The mean stops at the first gap.</summary>{missing.map(clock).join(", ")}</details>}
    {gaps === null ? <p>Receipt gaps unchecked. This requires a closed session with stored ticks.</p>
      : gaps.length ? <div className="text-yellow">Tick silence ≥10s · {gaps.map(g => formatIst(g.start) + "–" + formatIst(g.end)).join(", ")} IST. Treat overlapping patterns as uncertain.</div>
      : <p className="text-text-2">No receipt gaps of 10 seconds or longer detected.</p>}
    {!snapshots.length ? <p>No snapshots recorded for this session.</p> :
      <details>
        <summary className="cursor-pointer font-semibold">Inspect snapshots · IST</summary>
        <div className="mt-2 max-h-80 overflow-auto">
          <table className="data-table">
            <caption className="sr-only">Snapshots and closed-minute averages. Dashes indicate unavailable values.</caption>
            <thead><tr>{["Time","Spot","Mean","RSI","ATM strike","ATM PCR","Straddle","VIX","CE IV","PE IV","Unavailable inputs"].map(h =>
              <th scope="col" key={h}>{h}</th>)}</tr></thead>
            <tbody>{snapshots.map(s => <tr key={s.time}>
              <td>{formatIst(s.time)}</td><td>{fmt(s.spot)}</td><td>{fmt(s.mean)}</td>
              <td>{fmt(s.rsi)}</td><td>{fmt(s.atm)}</td><td>{s.pcr?.toFixed(3) ?? "—"}</td>
              <td>{fmt(s.straddle)}</td><td>{fmt(s.vix)}</td><td>{fmt(s.ce_iv)}</td><td>{fmt(s.pe_iv)}</td>
              <td className="whitespace-normal">{s.unavailable == null ? "Not recorded" :
                Object.entries(s.unavailable).map(([field, reason]) =>
                  (field + " - " + reason).replaceAll("_", " ")).join(", ") || "None reported"}</td>
            </tr>)}</tbody>
          </table>
        </div>
      </details>}
  </div>;
}

export function SessionReview({ data }: { data: Review }) {
  return <div className="space-y-4 text-table">
    <Panel title="Trade review" meta={<Badge intent="neutral">Original · PAPER · {data.trades.length}</Badge>}>
      {!data.trades.length && <p>No Original paper entries recorded for this date and index.</p>}
      {data.trades.map(t => <article key={t.id} className="space-y-3 border-b border-border py-3 last:border-0">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <strong>{t.strategy || "Unlabelled"} · {t.symbol}</strong>
          <Badge intent={t.net == null ? "neutral" : t.net < 0 ? "negative" : "positive"}>Net ₹ {fmt(t.net)}</Badge>
        </div>
        <div className="grid gap-3 md:grid-cols-2">
          <div className="space-y-1 rounded-md bg-surface-2 p-3">
            <h3 className="font-semibold">Entry · {formatIst(t.entry)} IST · Simulated fill ₹{fmt(t.execution.actual_entry)} · {t.source || "Source unknown"}</h3>
            <p>Entry reference ₹{fmt(t.entry_reference)}</p>
            {t.before ? <>
              <p>Last snapshot before or at entry · {formatIst(t.before.time)} ({Math.floor((Date.parse(t.entry)-Date.parse(t.before.time))/1000)}s earlier)</p>
              <p>Spot {fmt(t.before.spot)} · RSI {fmt(t.before.rsi)} · ATM PCR {t.before.pcr?.toFixed(3) ?? "—"} · VIX {fmt(t.before.vix)}</p>
            </> : <p>No earlier snapshot available.</p>}
          </div>
          <div className="space-y-1 rounded-md bg-surface-2 p-3">
            <h3 className="font-semibold">After entry · retrospective</h3>
            <p>{t.exit ? `Exit ${formatIst(t.exit)} · simulated fill ₹${fmt(t.execution.actual_exit)} · ${t.reason ?? "—"} · ${t.fill ?? "Source unknown"}` : "Position open"}</p>
            {t.exit && <p>Exit reference ₹{fmt(t.exit_reference)} · Final quantity {t.execution.quantity ?? "—"}</p>}
            {!!t.execution.partial_exit_qty && <p>Partial fill · {t.execution.partial_exit_qty} × ₹{fmt(t.execution.partial_exit_price)}</p>}
            {t.event ? <p>{t.event.kind} trap candidate · {clock(t.event.at)} close {fmt(t.event.breakout)} · level {fmt(t.event.level)} · {clock(t.event.confirmed)} return {fmt(t.event.reversal)} <Evidence event={t.event}/></p>
              : <p>No matching reversal recorded for this entry minute and option side.</p>}
          </div>
        </div>
        {t.exit && <div className="flex flex-wrap items-center gap-3 rounded-md border border-border p-3">
          <span>Gross ₹{fmt(t.execution.gross_pnl)}</span>
          <span>Brokerage ₹{fmt(t.execution.brokerage)}</span>
          <span>Statutory charges ₹{fmt(t.execution.statutory_charges)}</span>
          <span>Calculated net ₹{fmt(t.execution.computed_net)}</span>
          <Badge intent={t.execution.reconciled === true ? "positive" : "warning"}>
            {t.execution.reconciled == null ? "Incomplete evidence" : t.execution.reconciled ?
              "Reconciled within ₹0.01" : "Check gross and net · net difference ₹" + fmt(t.execution.difference)}
          </Badge>
        </div>}
      </article>)}
    </Panel>
    <Panel title="Bull and bear traps" meta={<Badge intent="neutral">{data.events.length} candidates</Badge>}>
      <p className="mb-3 text-text-2">A five-minute close breaks the preceding 30-minute range. The next five-minute close returns inside it. Bull breaks above, bear breaks below. Only complete windows of stored candles qualify. This describes the reversal after it happens.</p>
      {data.events.length ? <div className="overflow-x-auto">
        <table className="data-table">
          <caption className="sr-only">Retrospective range reversals in IST</caption>
          <thead><tr>{["Type","Break","Level","Close","Return","Close inside","Tick evidence"].map(h => <th scope="col" key={h}>{h}</th>)}</tr></thead>
          <tbody>{data.events.map(e => <tr key={e.at}>
            <td>{e.kind}</td><td>{clock(e.at)}</td><td>{fmt(e.level)}</td><td>{fmt(e.breakout)}</td>
            <td>{clock(e.confirmed)}</td><td>{fmt(e.reversal)}</td><td><Evidence event={e}/></td>
          </tr>)}</tbody>
        </table>
      </div> : <p>No qualifying pattern in available windows. Each requires 40 consecutive minutes.</p>}
    </Panel>
  </div>;
}
