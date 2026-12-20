import { readFile } from "node:fs/promises";
import path from "node:path";

export const dynamic = "force-dynamic";
export async function GET() {
  try {
    const raw = await readFile(path.resolve(process.cwd(), "../backend/logs/workspace.json"), "utf8");
    const data = JSON.parse(raw);
    if (!(Math.abs(Date.now() - Date.parse(data.updated)) < 45000)) throw Error();
    return Response.json(data, {headers: {"Cache-Control": "no-store"}});
  } catch {
    return Response.json({detail: "Supervisor unavailable. Run start.ps1."}, {status: 503});
  }
}
