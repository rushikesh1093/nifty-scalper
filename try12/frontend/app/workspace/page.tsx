"use client";
import { useQuery } from "@tanstack/react-query";
import { backendWarning, originalStatus } from "@/lib/backendWarning";
import { queryKeys } from "@/lib/queryKeys";
import { healthCheck } from "@/lib/api";
import { useState } from "react";
import { Activity, ChevronDown, CircleCheck, TriangleAlert } from "lucide-react";

const panes = [
  ["intelligence","All accounts"],["monitor","Trade audit"],
  ["trial","Improved vs original"],["shadow","Momentum fallback"]
] as const;
type Service = { status:string; pid?:number|null; starts?:number; port?:number };
type Health = {
  updated:string; direct?:boolean; dependencies?:boolean; paused?:boolean;
  services:Record<string,Service>; events:{at:string;name:string;pid:number}[];
};
const ist = (at:string) => new Date(at).toLocaleTimeString("en-IN",{timeZone:"Asia/Kolkata",hour12:false});

export default function Workspace() {
  const [index,setIndex] = useState(0);
  const {data,isError,isPending} = useQuery<Health>({
    queryKey:["workspace-health"],refetchInterval:10000,retry:false,
    queryFn: async()=>{
      const r=await fetch("/desk/system",{cache:"no-store",signal:AbortSignal.timeout(5000)});
      if(!r.ok) throw Error("Status check failed");
      return r.json();
    }
  });
  // Observe the header's shared health query without starting another poll.
  const health = useQuery({queryKey:queryKeys.health, queryFn:healthCheck, enabled:false});
  const warning = health.isError ? "Health unavailable" : health.data ? backendWarning(health.data) : "Checking health";
  const services=Object.entries(data?.services??{}).map(([name,service]): [string,Service] =>
    name === "Original" ? [name,{...service,status:originalStatus(service.status,warning)}] : [name,service]);
  const warnings=services.filter(([,s])=>s.status!=="Ready");
  const ok=!!data && !isError && (data.direct || data.dependencies) && !data.paused && !warnings.length;
  const [panel,title]=panes[index];
  return <div className="mx-auto max-w-[1600px]">
    <details className="border-b border-border bg-surface px-4 py-3">
      <summary className="flex cursor-pointer flex-wrap items-center gap-3 text-sm">
        <Activity size={17} className="text-text-2"/>
        <strong>Paper workspace</strong>
        <span className={ok?"flex items-center gap-2 text-emerald-400":"flex items-center gap-2 text-amber-300"}>
          {ok?<CircleCheck size={15}/>:<TriangleAlert size={15}/>}
          {isPending?"Checking services":isError?"Service check unavailable":data?.paused?"Recovery paused":!data?.direct&&!data?.dependencies?"Check PostgreSQL and Redis":ok?"All services ready":warnings.map(([k,s])=>k+" · "+s.status).join(" / ")}
        </span>
        {data?.direct && !isError && <span className="text-xs text-text-2">Direct checks · Auto-restart off</span>}
        <span className="ml-auto flex items-center gap-2 text-xs text-text-2">{data && !isError?ist(data.updated)+" IST · ":""}System <ChevronDown size={14}/></span>
      </summary>
      {!isError && data && <div className="py-3 text-sm">
        <div className="grid grid-cols-2 gap-2 md:grid-cols-4">
          {services.map(([name,s])=><div key={name} className="rounded-lg border border-border p-3">
            <strong>{name}</strong><div className={s.status==="Ready"?"text-emerald-400":"text-amber-300"}>{s.status}</div>
            <small className="text-text-2">{data.direct ? "Local port "+s.port : "PID "+(s.pid??"—")+" · "+s.starts+" starts in 15 min"}</small>
          </div>)}
          {!data.direct && <div className="rounded-lg border border-border p-3">PostgreSQL &amp; Redis<div>{data.dependencies?"Connected":"Check services"}</div><small>Recovery {data.paused?"paused":"enabled"}</small></div>}
        </div>
        {data.events.slice(-3).reverse().map(e=><p key={e.at} className="mt-2 text-text-2">{ist(e.at)} IST · Started {e.name} · PID {e.pid}</p>)}
      </div>}
    </details>
    <nav aria-label="Paper views" className="flex gap-2 overflow-x-auto border-b border-border px-4 py-2">
      {panes.map(([key,label],i)=><button key={key} aria-pressed={index===i} onClick={()=>setIndex(i)}
        className={"shrink-0 rounded-lg px-3 py-2 text-sm font-medium "+(i===index?"bg-indigo-500/20 text-indigo-200":"text-text-2 hover:bg-surface-3")}>{label}</button>)}
    </nav>
    <iframe key={panel} title={title} src={"/desk/view/"+panel} className="block w-full border-0" style={{height:"calc(100dvh - 206px)",minHeight:520}}/>
  </div>;
}
