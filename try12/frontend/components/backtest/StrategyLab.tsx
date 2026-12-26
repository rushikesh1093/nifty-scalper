"use client";
import Link from "next/link";
import {useEffect,useState} from "react";
import {ComposedChart,Area,CartesianGrid,Line,ReferenceLine,ResponsiveContainer,Tooltip,XAxis,YAxis} from "recharts";
import {ArrowUpRight,Download,FlaskConical,History,Play,Settings2} from "lucide-react";
import "./lab.css";

const api="/desk/lab/runs";
const names:Record<string,string>={MOMENTUM_BURST:"Momentum Burst",EMA_RSI_PULLBACK_15M:"EMA RSI",AFTERNOON_CONTINUATION:"Afternoon Continuation"};
const sources:Record<string,string>={model:"Historical model",recorded:"Recorded replay",forward:"Forward snapshot"};
const variants:Record<string,string>={baseline:"Baseline",fallback:"Fallback only",momentum_fallback:"Momentum fallback only",selector:"Option selection · A/B/C",expanded:"Expanded strikes",intelligent:"Intelligent selection",second:"Second afternoon slot",strike:"Extra strike",swing:"Afternoon swing stop",lock:"Momentum profit lock",confirm:"Strong close",spread:"Double spread",capital:"Compare capital",stress:"Stress tests",remove:"Remove strategy",low:"Volatility −15%",high:"Volatility +15%"};
const info:Record<string,string>={momentum_fallback:"Try additional strikes only for Momentum Burst after original sizing and any trial retry fail. Other strategies retain their original choices.",fallback:"Try extra strikes at the same expiry only after existing choices and any trial retry fail sizing. All risk limits stay in force.",selector:"A · Existing rules    B · One ITM to three OTM    C · Estimated net return across eligible strikes and expiries. Paper rules stay unchanged.",baseline:"Compare the selected paper profiles using their existing research rules.",second:"Allow Afternoon Continuation once in either daily slot. Keep the 15-minute cooldown after a loss.",strike:"Try one further out-of-the-money strike after the standard choices.",swing:"Tighten the afternoon stop using the preceding 15-minute swing.",lock:"Raise the premium stop to +0.25R once Momentum reaches +1R.",confirm:"Require the setup to close in the strongest quarter of its five-minute range.",spread:"Double the bid–ask spread with unchanged fees.",capital:"Compare ₹50k, ₹80k and ₹1 lakh with your selected capital. Daily risk scales at 3%.",stress:"Compare double spread and ±15% volatility against the baseline.",remove:"Replay without the selected strategy and measure displaced trades."};
const tabs=["Overview","Strategies","Trades","Blockers","Experiments"];
const base={source:"model",book:"both",strategy:Object.keys(names),capital:80000,period:"all",experiment:"baseline",remove:"AFTERNOON_CONTINUATION"};
type Config=typeof base;
type Choice={fallback?:boolean;strike:number;mid:number;expiry?:string;delta?:number;gamma?:number;decay?:number;minutes?:number;up?:number;down?:number;ev?:number|null;n?:number;spread?:number;score?:number};
type Trade={fallback_reason?:string;at:string;strategy:string;symbol?:string;buy:number;stop?:number;sell:number;gross:number;net:number;brokerage:number;statutory:number;exit_time:string;exit_reason:string;strike:number;kind:string;expiry:string;qty:number;planned?:number;spread_slippage?:number;path?:[string,number][];raised?:[number,number];choices?:Choice[];source?:string[];events?:{at:string;type:string;to:number}[]};
type Decision={at:string;strategy:string;result:string;reason?:string;budget?:number;move?:number;choices?:Choice[]};
type Result={variant:string;capital:number;book:string;stats:{net:number;dd:number;trades:number;wins:number;fees:number};rows:Trade[];decisions:Decision[]};
type Meta={id:string;created:string;config:Config;range:string};
type Report=Meta & {coverage:string;results:Result[]};
const money=(n?:number|null)=>n==null?"—":n.toLocaleString("en-IN",{style:"currency",currency:"INR",maximumFractionDigits:2,minimumFractionDigits:0});
const sign=(n:number)=>n<0?"neg":n>0?"pos":"";
const title=(r:Result)=>(r.book==="current"?"Current":"Trial")+(r.variant==="baseline"?"":" · "+(r.variant==="capital"?money(r.capital):variants[r.variant]));
const contract=(t:Trade)=>t.symbol||t.strike+" "+t.kind+" · "+t.expiry;
const mean=(r:Result)=>r.stats.trades?r.stats.net/r.stats.trades:null;
const pct=(n:number,d:number)=>d?(n*100/d).toFixed(1)+"%":"—";
const net=(rows:Trade[])=>rows.reduce((v,t)=>v+t.net,0);
const verdict=(a:Result,b:Result)=>{
 if(a===b)return "Reference";
 if(a.capital!==b.capital)return "Compare returns";
 if(b.stats.net<a.stats.net||b.stats.dd>a.stats.dd)return "Reject";
 const fills=new Map(a.rows.map(t=>[t.at+t.strategy,t.net]));
 const changed=b.rows.filter(t=>fills.get(t.at+t.strategy)!==t.net).length;
 if(!changed&&a.rows.length===b.rows.length)return "No change";
 return changed<20?"Limited evidence":"Review further";
};
function download(report:Report,blob:Blob,extension:string){
 const url=URL.createObjectURL(blob);
 const a=document.createElement("a");
 a.href=url;
 a.download="strategy-lab-"+report.id.slice(0,8)+"."+extension;
 a.click();
 setTimeout(()=>URL.revokeObjectURL(url),2000);
}
function csv(report:Report){
 const header=["profile","variant","capital","at","strategy","contract","quantity","entry","exitTime","exit","reason","gross","brokerage","statutory","net","fallback_reason"];
 const lines=report.results.flatMap(r=>r.rows.map(t=>[r.book,r.variant,r.capital,t.at,t.strategy,contract(t),t.qty,t.buy,t.exit_time,t.sell,t.exit_reason,t.gross,t.brokerage,t.statutory,t.net,t.fallback_reason||""]));
 download(report,new Blob([[header,...lines].map(row=>row.map(v=>JSON.stringify(v)).join(",")).join("\r\n")],{type:"text/csv"}),"csv")
}
function Table({head,children}:{head:string[];children:React.ReactNode}){
 return <div className="labTable"><table><thead><tr>{head.map(h=><th key={h}>{h}</th>)}</tr></thead><tbody>{children}</tbody></table></div>
}
const palette=["#929cff","#39d6b2","#f2ba6e","#f08aa2","#66c5f7","#c994fb","#b1d875","#ff9261"];
const tip={background:"#151f30",border:"1px solid #344257",borderRadius:10,color:"#f4f6ff",fontSize:12};
function Chart({results}:{results:Result[]}){
 const days=new Set<string>();const byDay=results.map(r=>{const m=new Map<string,number>();for(const t of r.rows){const d=t.at.slice(0,10);days.add(d);m.set(d,(m.get(d)||0)+t.net)}return m});
 const sums=results.map(()=>0);
 const data=["Start",...Array.from(days).sort()].map(d=>{const point:Record<string,number|string>={date:d};results.forEach((r,i)=>{sums[i]+=byDay[i].get(d)||0;point[title(r)]=+sums[i].toFixed(2)});return point});
 return <section><div className="labLine"><h2>Cumulative net P&L</h2><small>Closed trades · INR</small></div>
 <div className="labLegend">{results.map((r,i)=><span key={i} style={{color:palette[i]}}>● {title(r)}</span>)}</div>
 {!days.size?<p>No closed trades in this window.</p>:<ResponsiveContainer width="100%" height={245}><ComposedChart data={data} margin={{top:10,right:16,left:0,bottom:0}}>
 <defs><linearGradient id="labFill" x1="0" x2="0" y1="0" y2="1"><stop offset="0%" stopColor="#8995ff" stopOpacity={.23}/><stop offset="100%" stopColor="#8995ff" stopOpacity={0}/></linearGradient></defs>
 <CartesianGrid vertical={false} stroke="#233044" strokeDasharray="3 5"/><XAxis dataKey="date" minTickGap={45} tickFormatter={d=>String(d).slice(0,7)} tickLine={false} axisLine={false}/><YAxis tickFormatter={v=>Math.abs(v)>=1000?v/1000+"k":String(v)} width={48} axisLine={false} tickLine={false}/><Tooltip contentStyle={tip} formatter={v=>money(Number(v))}/>{results.map((r,i)=><Area key={i} type="linear" dataKey={title(r)} stroke={palette[i]} strokeWidth={2} fill={i===0?"url(#labFill)":"transparent"} isAnimationActive={false}/>)}</ComposedChart></ResponsiveContainer>}</section>
}
function Replay({t}:{t:Trade}){
 const path=t.path||[];
 const [end,setEnd]=useState(path.length);
 const points=path.slice(0,end).map(([time,price],i)=>({time,price,stop:t.raised&&i>t.raised[0]?t.raised[1]:t.stop}));
 const moves=points.map(p=>(p.price-t.buy)*t.qty);
 return <section className="labReplay"><div className="labLine"><h2>{contract(t)}</h2><b className={sign(t.net)}>{money(t.net)} net</b></div>
 <p>{names[t.strategy]} · {t.at.slice(0,10)} · {t.qty} units · {t.at.slice(11,19)} → {t.exit_time} IST · {t.exit_reason}</p>
 <div className="labLegend">{Object.entries({"Entry":t.buy,"Initial stop":t.stop,"Exit":t.sell,"Gross":t.gross,"Brokerage":t.brokerage,"Statutory":t.statutory,"Spread + slip in fills":t.spread_slippage,"Planned risk":t.planned}).map(([k,v])=>v!=null&&<span key={k}>{k} <strong>{money(v)}</strong></span>)}</div>
 {path.length>0?<><ResponsiveContainer width="100%" height={195}><ComposedChart data={points}><XAxis dataKey="time" minTickGap={48}/><YAxis domain={["auto","auto"]}/><Tooltip contentStyle={tip}/><Area dataKey="price" isAnimationActive={false} stroke="#9ca6ff" fill="#293456"/><Line dataKey="stop" stroke="#ff8797" type="stepAfter" dot={false} isAnimationActive={false}/><ReferenceLine y={t.buy} stroke="#41d9b7" strokeDasharray="4 3" ifOverflow="extendDomain"/>{end===path.length&&<ReferenceLine y={t.sell} stroke="#ffbf76" ifOverflow="extendDomain"/>}</ComposedChart></ResponsiveContainer>
 <input aria-label="Replay through price sample" type="range" min={1} max={path.length} value={end} onChange={e=>setEnd(+e.target.value)}/>
 <p>Through {points[points.length-1]?.time} · Best {money(Math.max(0,...moves))} · Worst {money(Math.min(0,...moves))} · {t.source?"Sampled last prices":"Modeled mid prices"} before costs</p>
 <small>Entry in green · Exit in amber{t.stop?" · Stop in red":""}{t.raised&&end>t.raised[0]?" · Stop raised to "+money(t.raised[1])+" after +1R":""}</small></>:<p>Price path unavailable for this snapshot.</p>}
 {t.fallback_reason&&<p>Fallback entry · Original sizing rejection · {t.fallback_reason.replaceAll("_"," ")}</p>}
 {t.source&&<p>Fill sources · {t.source.join(" → ")}</p>}
 {t.choices?.[0]?.expiry?<><h2>Contract ranking</h2>
 <p>{t.choices[0].n} earlier sessions · {t.choices[0].minutes} min horizon · Highlighted row passed sizing. Estimated net uses prior spot moves and three volatility scenarios. Estimates begin at 20 observations.</p>
 <Table head={["Strike","Expiry","Premium","Score","Spread","|Delta|","Gamma","Time decay","Target net","Stop net","Est. net"]}>
 {t.choices.map((c,i)=><tr key={i} className={c.strike===t.strike&&c.expiry===t.expiry?"selected":""}><td>{c.strike===t.strike&&c.expiry===t.expiry?"✓ ":""}{c.strike} {t.kind}</td><td>{c.expiry}</td><td>{money(c.mid)}</td><td>{c.score}</td><td>{c.spread}%</td><td>{c.delta}</td><td>{c.gamma}</td><td>{money(c.decay)}</td><td>{money(c.up)}</td><td>{money(c.down)}</td><td className={sign(c.ev??0)}>{money(c.ev)}</td></tr>)}</Table>
 <p>Target uses twice the spot risk when the plan has no fixed target. Time decay is per unit. Net scenarios include costs for one lot and assume a fill at the premium stop if reached.</p></>:!!t.choices?.length&&<p>Ranked strikes · {t.choices.map(c=>c.strike+" @ "+money(c.mid)+(c.fallback?" (fallback)":"")).join("   /   ")}</p>}
 </section>
}
function Detail({r,tab}:{r:Result;tab:string}){
 const [idx,setIdx]=useState(r.rows.length-1);
 const [filter,setFilter]=useState("");
 const [count,setCount]=useState(25);
 const reasons:Record<string,number>={};
 for(const d of r.decisions)if(d.result!=="FILLED")reasons[d.result]=(reasons[d.result]||0)+1;
 const rejected=r.decisions.filter(d=>d.result!=="FILLED"&&(!filter||filter===d.result));
 const grouped=tab==="Strategies"?Object.keys(names):[...new Set(r.rows.map(t=>t.at.slice(0,7)))].reverse();
 if(tab==="Trades")return <>{r.rows[idx]&&<Replay t={r.rows[idx]} key={idx}/>}<section><h2>Trade history</h2><p>Select a fill to inspect its price path and costs.</p><Table head={["Entry · IST","Strategy","Option","Buy","Sell","Exit","Net"]}>{r.rows.map((t,i)=><tr key={i} className={i===idx?"selected":""}><td><button onClick={()=>{setIdx(i);document.querySelector(".labReplay")?.scrollIntoView({block:"start"})}}>{t.at.slice(0,16).replace("T"," ")}</button></td><td>{names[t.strategy]}</td><td>{contract(t)}</td><td>{t.buy}</td><td>{t.sell}</td><td>{t.exit_reason}</td><td className={sign(t.net)}>{money(t.net)}</td></tr>).reverse()}</Table>{!r.rows.length&&<p>No closed trades yet.</p>}</section></>;
 if(tab==="Blockers")return <><section><h2>Signal decisions</h2><p>{r.decisions.length} distinct setups · {r.decisions.filter(d=>d.result==="FILLED").length} entered · {r.decisions.filter(d=>d.result!=="FILLED").length} other decisions</p>
 <div className="labLegend"><button aria-pressed={!filter} onClick={()=>setFilter("")}>All reasons</button>{Object.entries(reasons).sort((a,b)=>b[1]-a[1]).map(([k,v])=><button key={k} aria-pressed={filter===k} onClick={()=>{setFilter(k);setCount(25)}}>{k.replaceAll("_"," ").toLowerCase()} · {v}</button>)}</div>
 <p>15-minute move shows NIFTY points in the signal direction. Positive means favorable. It excludes option costs and is unavailable across gaps.</p>
 <Table head={["Time · IST","Strategy","Reason","Premium budget","Ranked strikes @ mid","15m move"]}>{rejected.slice().reverse().slice(0,count).map((d,i)=><tr key={i}><td>{d.at.slice(0,16).replace("T"," ")}</td><td>{names[d.strategy]}</td><td>{d.reason||d.result.replaceAll("_"," ")}</td><td>{money(d.budget)}</td><td>{d.choices?.map(c=>c.strike+(c.expiry?" "+c.expiry:"")+" @ "+money(c.mid)).join(" / ")||"—"}</td><td className={sign(d.move||0)}>{d.move??"—"}</td></tr>)}</Table>
 {rejected.length>count&&<button onClick={()=>setCount(count+50)}>Show more</button>}{!rejected.length&&<p>No recorded rejections.</p>}</section></>;
 return <section><h2>{tab==="Strategies"?"Strategy contributions":"Monthly performance"}</h2>
 <Table head={[tab==="Strategies"?"Strategy":"Month","Trades","Win rate","Net / trade","Fees","Net P&L"]}>{grouped.map(k=>{const list=r.rows.filter(t=>tab==="Strategies"?t.strategy===k:t.at.startsWith(k));return <tr key={k}><td>{names[k]||k}</td><td>{list.length}</td><td>{pct(list.filter(t=>t.net>0).length,list.length)}</td><td>{money(list.length?net(list)/list.length:null)}</td><td>{money(list.reduce((v,t)=>v+t.brokerage+t.statutory,0))}</td><td className={sign(net(list))}>{money(net(list))}</td></tr>})}</Table>{!r.rows.length&&<p>No closed trades in this window.</p>}</section>
}
function Results({data}:{data:Report}){
 const [tab,setTab]=useState(data.config.experiment==="baseline"?"Overview":"Experiments");
 const [selected,setSelected]=useState(0);
 const results=data.results,r=results[selected],s=r.stats;
 const source=data.config.source;
 const reference=(item:Result)=>results.find(a=>a.book===item.book&&a.variant==="baseline")!;
 return <>
 <div className="labLine labSummary"><div><b>{sources[source]} · {variants[data.config.experiment]} · {data.range}</b><p>{data.coverage}</p></div>
 <div className="labActions"><button onClick={()=>csv(data)}><Download size={14}/> Trades CSV</button><button onClick={()=>download(data,new Blob([JSON.stringify(data)],{type:"application/json"}),"json")}><Download size={14}/> Full JSON</button></div></div>
 <div className="labNote">{source==="model"?"Modeled option prices · Fixed 65-unit lot · Spread and slippage included in fills · Missing VIX can block entries.":source==="recorded"?"Archived replay · Dec 16 only · Minute quotes with tick checks for Momentum.":"Read-only paper snapshot · Run again to refresh."} Brokerage and statutory fees deducted. Drawdown uses closed trades.</div>
 <div className="labLine"><div className="labTabs">{tabs.map(k=><button aria-pressed={tab===k} key={k} onClick={()=>setTab(k)}>{k}</button>)}</div>
 <select aria-label="Inspect result" value={selected} onChange={e=>setSelected(+e.target.value)}>{results.map((v,i)=><option key={i} value={i}>{title(v)}</option>)}</select></div>
 <div className="labCards">{[["Net profit",money(s.net),pct(s.net,r.capital)+" of capital",sign(s.net)],["Max drawdown",money(s.dd),pct(s.dd,r.capital)+" of capital",""],["Closed trades",String(s.trades),s.wins+" wins · "+pct(s.wins,s.trades),""],["Net / trade",money(mean(r)),money(s.fees)+" fees",sign(s.net)]].map(([k,v,h,c])=><section key={k}><small>{k}</small><strong className={c}>{v}</strong><small>{h}</small></section>)}</div>
 {(tab==="Overview"||tab==="Experiments")&&<>
 <section><h2>{tab==="Experiments"?"Experiment comparison":"Account comparison"}</h2>
 <Table head={["Profile","Capital","Trades","Net profit","Return","Max DD","Fees",tab==="Experiments"?"Verdict":"Net / trade"]}>{results.map((item,i)=>{const a=reference(item),v=item.stats;return <tr key={i} className={i===selected?"selected":""}><td><button onClick={()=>setSelected(i)}>{title(item)}</button></td><td>{money(item.capital)}</td><td>{v.trades}</td><td className={sign(v.net)}>{money(v.net)}</td><td>{pct(v.net,item.capital)}</td><td>{money(v.dd)}</td><td>{money(v.fees)}</td><td>{tab==="Experiments"?verdict(a,item):money(mean(item))}</td></tr>})}</Table>
 {data.config.experiment.endsWith("fallback")&&results.filter(v=>v.variant.endsWith("fallback")).map(v=>{
 const a=reference(v);
 const keys=new Set(v.rows.map(t=>t.at+t.strategy));
 const skipped=a.rows.filter(t=>!keys.has(t.at+t.strategy));
 const extra=v.rows.filter(t=>t.fallback_reason);
 return <p key={v.book}>{title(v)} · {extra.length} fallback fills ({money(net(extra))} net) · {skipped.length} displaced baseline trades ({money(net(skipped))} baseline net)</p>
 })}
 {data.config.experiment==="selector"&&<p>Inspect Expanded strikes or Intelligent selection in Trades to compare contracts. The intelligent ranking uses up to 100 previous strategy observations and falls back to the expanded score during warm-up. A higher estimated return can still be negative.</p>}
 {tab==="Experiments"&&<>{results.filter(v=>v.variant!=="baseline").map((v,i)=>{const a=reference(v);return <p key={i}>{title(v)} vs {title(a)} · Trades {v.stats.trades-a.stats.trades} · Profit change <b className={sign(v.stats.net-a.stats.net)}>{money(v.stats.net-a.stats.net)}</b> · Drawdown change {money(v.stats.dd-a.stats.dd)}</p>})}
 <p>{data.config.experiment==="baseline"?"Select an experiment above and run to compare it with the baseline.":"Lower profit or higher drawdown triggers rejection. Fewer than 20 changed or new fills limits evidence. These are research screens only."}</p></>}
 </section><Chart results={results}/></>}
 {tab!=="Experiments"&&<Detail key={selected+tab} r={r} tab={tab}/>}
 <small>Saved {new Date(data.created).toLocaleString("en-IN")} · {data.config.strategy.map(k=>names[k]).join(" / ")} · {money(r.capital)} starting capital</small>
 </>
}
async function request(path:string,options?:RequestInit){
 const res=await fetch(api+path,{cache:"no-store",...options});
 const offline="Strategy Lab is unavailable. Check port 8021 in Workspace.";
 if(!res.headers.get("content-type")?.includes("application/json")) throw Error(offline);
 const result=await res.json().catch(()=>{throw Error("Strategy Lab returned an invalid response.")});
 if(!res.ok) throw Error(typeof result?.detail==="string"?result.detail:res.status>=500?offline:"Check research settings.");
 return result;
}
export default function StrategyLab(){
 const [q,set]=useState(base);
 const [data,show]=useState<Report>();
 const [history,list]=useState<Meta[]>([]);
 const [busy,wait]=useState(false);
 const [error,warn]=useState("");
 const [saved,toggle]=useState(false);
 const model=q.source==="model";
 const changed=data&&JSON.stringify(data.config)!==JSON.stringify(q);
 async function load(id?:string,run=false){
    wait(true);warn("");
    try{
        if(run){const result:Meta=await request("",{method:"POST",headers:{"Content-Type":"application/json","X-Lab":"offline"},body:JSON.stringify(q)});id=result.id}
        const studies:Meta[]=await request("");list(studies);
        const key=id||studies[0]?.id;
        if(key){const result:Report=await request("/"+key);show(result);set(result.config);toggle(false)}
    }catch(e){warn(e instanceof TypeError?"Strategy Lab is offline. Check Workspace for service health.":e instanceof Error?e.message:String(e))}
    finally{wait(false)}
 }
 useEffect(()=>{void load()},[]); // eslint-disable-line react-hooks/exhaustive-deps
 return <div className="lab">
 <div className="labLine"><div><div className="labTag"><FlaskConical size={14}/> NIFTY OPTIONS <span> / </span> OFFLINE RESEARCH</div><h1>Strategy Lab</h1></div>
 <div className="labActions"><button onClick={()=>toggle(!saved)}><History size={15}/> Saved runs</button><Link href="/backtest/advanced"><Settings2 size={15}/> Advanced</Link></div></div>
 {saved&&<section><h2>Recent studies</h2>{history.length===0&&<p>No saved studies yet.</p>}{history.map(h=><button key={h.id} disabled={busy} className="labSaved" onClick={()=>load(h.id)}>{new Date(h.created).toLocaleString("en-IN")} · {sources[h.config.source]} · {h.config.book} · {money(h.config.capital)} · {variants[h.config.experiment]} · {h.range} <ArrowUpRight size={15}/></button>)}</section>}
 <section className="labSetup"><fieldset disabled={busy}><div className="labFields">
 <label>Data<select value={q.source} onChange={e=>set({...base,source:e.target.value,book:q.book})}>{Object.entries(sources).map(([k,v])=><option value={k} key={k}>{v}</option>)}</select></label>
 <label>Account<select value={q.book} onChange={e=>set({...q,book:e.target.value})}><option value="both">Both accounts</option><option value="current">Current</option><option value="trial">Trial</option></select></label>
 {model&&<><label>Capital<select value={q.capital} onChange={e=>set({...q,capital:+e.target.value})}>{[30000,35000,40000,50000,80000,100000].map(v=><option value={v} key={v}>{money(v)}</option>)}</select></label>
 <label>Period<select value={q.period} onChange={e=>set({...q,period:e.target.value})}><option value="all">All history</option><option value="recent">From 23 Oct 2025</option><option value="early">Before 23 Oct 2025</option><option value="complete">Complete days</option></select></label></>}
 {q.source!=="forward"&&<label>Experiment<select value={q.experiment} onChange={e=>set({...q,experiment:e.target.value})}>{Object.entries(variants).filter(([k])=>model?!["low","high","expanded","intelligent"].includes(k):["baseline","second"].includes(k)).map(([k,v])=><option key={k} value={k}>{v}</option>)}</select></label>}
 {q.experiment==="remove"&&<label>Exclude<select value={q.remove} onChange={e=>set({...q,remove:e.target.value})}>{q.strategy.map(k=><option key={k} value={k}>{names[k]}</option>)}</select></label>}
 </div><div className="labLine"><div className="labLegend">{model?Object.entries(names).map(([k,v])=><label key={k}><input type="checkbox" checked={q.strategy.includes(k)} onChange={e=>{const strategy=e.target.checked?[...q.strategy,k]:q.strategy.filter(n=>n!==k);set({...q,strategy,remove:strategy.includes(q.remove)?q.remove:strategy[0]||k})}}/>{v}</label>):<small>₹80,000 · All three strategies · {q.source==="recorded"?"16 Dec 2026":"Read-only monitor"}</small>}</div>
 <button className="labRun" disabled={!q.strategy.length||(q.experiment==="remove"&&q.strategy.length<2)} onClick={()=>load(undefined,true)}><Play size={14} fill="currentColor"/>{busy?"Working…":model?"Run backtest":q.source==="forward"?"Read snapshot":"Load replay"}</button></div>
 <small>{q.source==="forward"?"Reads paper positions and decisions from the local monitor.":info[q.experiment]}</small></fieldset></section>
 {error&&<p role="alert" className="neg">{error} <button onClick={()=>load()}>Retry connection</button></p>}
 {busy&&<div role="status" className="labNote">Loading research data. Full comparisons may take several minutes. Both paper accounts continue independently.</div>}
 {changed&&<div className="labNote">Settings changed. Results below still show the last saved run.</div>}
 {data?<Results key={data.id} data={data}/>:!busy&&<section><h2>Compare your paper strategies</h2><p>Run a baseline to see returns after costs, drawdowns and individual decisions.</p></section>}
 </div>
}
