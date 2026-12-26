export function localSocket(base: string) {
  if (typeof window === "undefined" || !["localhost", "127.0.0.1"].includes(location.hostname)) return base;
  return /^ws:\/\/(localhost|127\.0\.0\.1):8000\//.test(base)
    ? location.origin.replace(/^http/, "ws") + "/api/v1" : base;
}
