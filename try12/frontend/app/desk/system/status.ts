const targets = [
  ["Original", 8000, "/health"],
  ["Improved", 8018, "/status"],
  ["Shadow", 8022, "/status"],
  ["Monitor", 8020, "/status"],
  ["Strategy Lab", 8021, "/health"],
  ["Intelligence", 8023, "/status"],
] as const;

export function classify(port: number, data: Record<string, unknown>, now = Date.now()) {
  if (port === 8021) return data.service === "strategy-lab" ? "Ready" : "Unexpected service";
  if (port === 8000) {
    if (data.status !== "ok" || data.redis !== "ok" || data.session_valid !== true ||
        data.feed_connected !== true) return "Check backend health";
    if (data.history_status === "degraded") return "Check candle history";
    return "Ready";
  }
  if ((port === 8022 && data.account !== "momentum-shadow") ||
      (port === 8023 && data.service !== "intelligence") ||
      (port === 8020 && !Array.isArray(data.alerts)) ||
      (port === 8018 && (!data.state || data.account))) return "Unexpected service";
  const age = now - Date.parse(String(data.updated));
  const worker = port === 8018 || port === 8022;
  if (!Number.isFinite(age) || age < -5000 || age > (worker ? 45000 : 120000)) return "Stale heartbeat";
  if (worker && data.state !== "Monitoring" && data.state !== "Waiting for weekday session")
    return "Check paper controls";
  return Array.isArray(data.alerts) && data.alerts.length ? "Review alerts" : "Ready";
}

export async function directStatus() {
  const services = await Promise.all(targets.map(async ([name, port, path]) => {
    let status = "Unavailable";
    try {
      const response = await fetch(`http://127.0.0.1:${port}${path}`, {
        cache: "no-store", redirect: "error", signal: AbortSignal.timeout(3000),
      });
      if (response.ok) status = classify(port, await response.json());
    } catch {
      // Keep a single offline service from hiding the other heartbeat results.
    }
    return [name, { status, port }] as const;
  }));
  return {direct: true, updated: new Date().toISOString(),
    services: Object.fromEntries(services), events: []};
}
