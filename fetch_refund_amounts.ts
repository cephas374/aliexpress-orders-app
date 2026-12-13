/** Fill missing refund amounts from the reverse-line detail API. Resume-safe. */
import { appendFileSync, existsSync, mkdirSync, readFileSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join, resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { Database } from "bun:sqlite";

// Location of the optional aliexpress-mcp checkout (set by "python configure.py").
const appDir = dirname(new URL(import.meta.url).pathname);
const mcpDir = resolve(process.env.ALIEXPRESS_MCP_DIR?.trim() || join(appDir, "aliexpress-mcp"));
const mcpModule = (rel: string) => pathToFileURL(join(mcpDir, rel)).href;

if (!existsSync(join(mcpDir, "src", "config.ts"))) {
  console.error("aliexpress-mcp not found at " + mcpDir + ". Set ALIEXPRESS_MCP_DIR in .env (python configure.py).");
  process.exit(1);
}

const { loadConfig } = await import(mcpModule("src/config.ts"));
const { createContext } = await import(mcpModule("src/context.ts"));
const { MtopError } = await import(mcpModule("src/core/errors.ts"));

const API = "mtop.aliexpress.buyer.reverse.batch.reverselinerenderforbuyer";
const cachePath =
  process.env.ALIEXPRESS_MCP_CACHE?.trim() || join(homedir(), ".config", "aliexpress-mcp", "cache.db");
const outPath =
  process.env.REFUND_AMOUNT_OUT?.trim() || join(appDir, "data", "mcp-export", "refund-amounts.jsonl");

type Line = {
  reverse_order_line_id: string;
  order_line_id: string;
  order_id: string;
};

function doneIds(path: string): Set<string> {
  const ids = new Set<string>();
  try {
    for (const line of readFileSync(path, "utf8").split("\n")) {
      if (!line.trim()) continue;
      const row = JSON.parse(line) as { reverseOrderLineId?: string };
      if (row.reverseOrderLineId) ids.add(row.reverseOrderLineId);
    }
  } catch {
    // first run
  }
  return ids;
}

const db = new Database(cachePath, { readonly: true });
const lines = db
  .query(
    `SELECT reverse_order_line_id, order_line_id, order_id
     FROM refunds
     WHERE reverse_order_line_id IS NOT NULL AND order_line_id IS NOT NULL`,
  )
  .all() as Line[];
db.close();

mkdirSync(outPath.slice(0, outPath.lastIndexOf("/")), { recursive: true });
const seen = doneIds(outPath);
const pending = lines.filter((row) => !seen.has(row.reverse_order_line_id));
console.log(`refund lines ${lines.length}, already saved ${seen.size}, to fetch ${pending.length}`);

const ctx = createContext(loadConfig());
const region = ctx.http.regional().region || "US";
let ok = 0;
let fail = 0;
try {
  for (const [index, row] of pending.entries()) {
    try {
      const res = await ctx.mtop.request<{ module?: { reverseRefundInfo?: { refundAmount?: { cent?: number; currency?: string; formatMoney?: string } } } }>({
        api: API,
        method: "POST",
        data: {
          shipTo: region,
          terminalType: "PC",
          tradeOrderLineId: row.order_line_id,
          reverseOrderLineId: row.reverse_order_line_id,
        },
      });
      const money = res.data?.module?.reverseRefundInfo?.refundAmount;
      const record = {
        reverseOrderLineId: row.reverse_order_line_id,
        orderId: row.order_id,
        orderLineId: row.order_line_id,
        cents: typeof money?.cent === "number" ? money.cent : null,
        currency: money?.currency ?? null,
        formatMoney: money?.formatMoney ?? null,
      };
      appendFileSync(outPath, `${JSON.stringify(record)}\n`);
      ok += 1;
      if (record.cents == null) fail += 1;
      await new Promise((r) => setTimeout(r, 2500));
    } catch (error) {
      fail += 1;
      const message = error instanceof MtopError ? error.ret : error instanceof Error ? error.message : String(error);
      console.error(`fail ${row.reverse_order_line_id}: ${message}`);
      if (message.includes("FAIL_SYS_USER_VALIDATE") || message.includes("TRAFFIC") || message.includes("RGV587")) {
        console.error("stopped: AliExpress blocked further detail calls");
        break;
      }
    }
    if ((index + 1) % 25 === 0) console.log(`progress ${index + 1}/${pending.length}`);
  }
} finally {
  ctx.dispose();
}
console.log(`saved ${ok}, missing-or-failed ${fail}, file ${outPath}`);
