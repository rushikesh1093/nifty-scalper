export function backendWarning(data: Record<string, unknown>): string | null {
  if (data.redis === "down" || data.redis === false) return "Redis down";
  if (typeof data.entry_block === "string" && data.entry_block.trim()) {
    return "Entries blocked · " + data.entry_block.replaceAll("_", " ");
  }
  if (data.session_valid === false) return "Broker session invalid";
  if (data.feed_connected === false) return "Feed disconnected";
  if (data.status !== "ok" || data.entry_block != null) return "Check backend health";
  if (data.history_status === "degraded") return "Check candle history";
  return null;
}

export function originalStatus(reported: string, warning: string | null) {
  if (reported === "Ready" || reported === "Check feed or database" ||
      reported === "Check backend health" || reported === "Check candle history") {
    if (warning) return warning;
    if (reported === "Check feed or database") return "Check backend snapshot";
  }
  return reported;
}
