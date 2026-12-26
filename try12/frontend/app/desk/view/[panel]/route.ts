import { readFile } from "node:fs/promises";
import path from "node:path";

const views = new Map([
  ["intelligence","intelligence.html"],["monitor","observer.html"],
  ["trial","forward_trial.html"],["shadow","momentum_shadow.html"],
]);

// Legacy views and the unified dashboard use the same templates and calculations.
export async function GET(_request: Request, ctx: {params: Promise<{panel:string}>}) {
  const {panel} = await ctx.params;
  const file = views.get(panel);
  if (!file) return new Response(null,{status:404});
  const src = await readFile(path.resolve(process.cwd(),"../backend/scripts",file),"utf8");
  const html = src
    .replace(/(["'])\/(status|today|report\/|quotes\/)/g, "$1/desk/"+panel+"/$2")
    .replace(/<nav aria-label="Trading workspace">[\s\S]*?<\/nav>/,"")
    .replace(/<nav aria-label="Primary">[\s\S]*?<\/nav>/,"")
    .replace(/<a href="http:\/\/127\.0\.0\.1:\d+\/[^"]*"[^>]*>[^<]*<\/a>/g,"")
    .replace("</head>", "<style>body{margin-top:0!important}body>header{padding-top:10px!important}body>header>b{display:none!important}main{padding-top:12px!important}</style></head>");
  return new Response(html,{headers:{"Content-Type":"text/html; charset=utf-8","Cache-Control":"no-store","Content-Security-Policy":"default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'self'; base-uri 'none'; object-src 'none'"}});
}
