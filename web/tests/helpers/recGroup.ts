import { readFileSync } from "node:fs";
import path from "node:path";
import vm from "node:vm";
import type { RecordRow } from "../../../labmon/types/api.generated";
import type { SharedRecGroup } from "../../src/bridge/types";

const CORE_JS_PATH = path.resolve(__dirname, "../../../labmon/overview_js/core.js");

let cachedFn:
  | ((rows: ReadonlyArray<RecordRow>, catOf?: (kind: string) => string) => ReadonlyArray<SharedRecGroup>)
  | null = null;

/** 直接从 labmon/overview_js/core.js 加载唯一实现的 recGroup，避免测试复制分组逻辑。 */
export function loadCoreRecGroup(): (
  rows: ReadonlyArray<RecordRow>,
  catOf?: (kind: string) => string,
) => ReadonlyArray<SharedRecGroup> {
  if (cachedFn) return cachedFn;
  const src = readFileSync(CORE_JS_PATH, "utf8");
  const start = src.indexOf("const rowKey =");
  const end = src.indexOf("const LANOFF =");
  if (start < 0 || end <= start) {
    throw new Error("未在 labmon/overview_js/core.js 中找到 rowKey/hostsOf/recGroup 片段");
  }
  const snippet = src.slice(start, end);
  const ctx = vm.createContext({
    evk: () => ["", "mute", "board"],
  });
  vm.runInContext(
    `${snippet}\nthis.__recGroup = (rows, catOf) => recGroup(rows, catOf, rowKey);`,
    ctx,
    { filename: "overview_js/core.js#recGroup" },
  );
  cachedFn = ctx.__recGroup as (
    rows: ReadonlyArray<RecordRow>,
    catOf?: (kind: string) => string,
  ) => ReadonlyArray<SharedRecGroup>;
  return cachedFn;
}
