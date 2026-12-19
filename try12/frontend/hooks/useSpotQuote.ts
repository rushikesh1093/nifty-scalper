"use client";
import { useQuery } from "@tanstack/react-query";
import { useNow } from "@/hooks/useNow";
import { useTickFeed } from "@/hooks/useTickFeed";
import { getTick } from "@/lib/api";
import { queryKeys } from "@/lib/queryKeys";
import { selectTick, useMarketStore } from "@/lib/store";
import { isExchangeOpenIst } from "@/lib/time";
import type { Tick } from "@/types/market";

export function tickTime(tick?: Tick | null) {
  const ts = tick?.ts;
  if (!ts) return 0;
  return Date.parse(/([zZ]|[+-]\d{2}:?\d{2})$/.test(ts) ? ts : ts + "Z") || 0;
}

// A connected socket can be silent. Never publish snapshots back into the tick store.
export function useSpotQuote(token: string) {
  const socket = useTickFeed(token);
  const live = useMarketStore(selectTick(token));
  const now = useNow(5000);
  const open = now && isExchangeOpenIst(now);
  const fresh = (time: number) => !!(open && now && time && Math.abs(now.getTime() - time) <= 60000);
  const snap = useQuery({
    queryKey: queryKeys.tick(token),
    queryFn: () => getTick(token),
    refetchInterval: open && !fresh(tickTime(live)) ? 15000 : false,
  });
  const tick = tickTime(live) > tickTime(snap.data) ? live : snap.data;
  const time = tickTime(tick);
  return { tick, snap, socket, time, fresh: fresh(time), open };
}
