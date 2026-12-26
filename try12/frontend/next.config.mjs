/** @type {import('next').NextConfig} */
const nextConfig = {
  reactStrictMode: true,
  devIndicators: false,
  experimental: { proxyTimeout: 1810000 },
  async rewrites() {
    const api = process.env.BACKEND_INTERNAL_URL ?? "http://127.0.0.1:8000/api/v1";
    const root = api.replace(/\/api\/v1\/?$/, "");
    return [
      { source: "/health", destination: root + "/health" },
      { source: "/api/v1/:path*", destination: api + "/:path*" },
      { source: "/desk/lab/runs", destination: "http://127.0.0.1:8021/runs" },
      { source: "/desk/lab/runs/:id", destination: "http://127.0.0.1:8021/runs/:id" },
      ...Object.entries({ monitor: 8020, intelligence: 8023, shadow: 8022, trial: 8018 }).map(([name,port]) => ({
        source: "/desk/" + name + "/:path*", destination: "http://127.0.0.1:" + port + "/:path*",
      })),
    ];
  },

  // The app uses no next/image. Unoptimized images skip the Image Optimization
  // API, the subject of several unpatched Next 14 advisories (docs/FRONTEND_AUDIT.md).
  images: { unoptimized: true },

  // `next dev` binds to 127.0.0.1 (package.json). Next 16 treats a page opened at
  // http://localhost:3000 as another origin for its dev resources, and the page
  // reloaded in a loop without ever fetching data. Both names are this machine.
  allowedDevOrigins: ["localhost", "127.0.0.1"],

  // Expose BACKEND_INTERNAL_URL to server-side Next.js code (SSR, Route Handlers,
  // Server Components).  This resolves to the Docker internal service name when
  // running in a container, and falls back to localhost for local development.
  // Usage in server code:
  //   const apiBase = process.env.BACKEND_INTERNAL_URL ?? process.env.NEXT_PUBLIC_API_URL;
  env: {
    BACKEND_INTERNAL_URL: process.env.BACKEND_INTERNAL_URL ?? "http://localhost:8000/api/v1",
  },
};

export default nextConfig;
