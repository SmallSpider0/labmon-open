import { createHash } from "node:crypto";
import { mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import vue from "@vitejs/plugin-vue";
import { build } from "vite";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
const WEB_ROOT = path.resolve(SCRIPT_DIR, "..");
const REPO_ROOT = path.resolve(WEB_ROOT, "..");
const DIST_DIR = path.resolve(REPO_ROOT, "labmon/web_dist");

const RUNTIME_NAME = "v2-runtime";
const ISLANDS = [
  { name: "v2-log", globalName: "LabmonV2Log" },
  { name: "v2-people", globalName: "LabmonV2People" },
  { name: "v2-disk", globalName: "LabmonV2Disk" },
  { name: "v2-overview", globalName: "LabmonV2Overview" },
  { name: "v2-project", globalName: "LabmonV2Project" },
  { name: "v2-ops", globalName: "LabmonV2Ops" },
  { name: "v2-colab", globalName: "LabmonV2Colab" },
];

const SHARED_DEFINE = {
  __VUE_OPTIONS_API__: "false",
  __VUE_PROD_DEVTOOLS__: "false",
  __VUE_PROD_HYDRATION_MISMATCH_DETAILS__: "false",
  "process.env.NODE_ENV": '"production"',
};

const SHARED_FILTER_MENU_VIRTUAL = "\0labmon-shared-filter-menu";
const FILTER_MENU_SUFFIX = path.join("src", "components", "FilterMenu.vue");

function externalSharedFilterMenuPlugin() {
  return {
    name: "labmon-external-shared-filter-menu",
    enforce: "pre",
    resolveId(source, importer) {
      if (!source.endsWith("FilterMenu.vue")) return null;
      const baseDir = importer ? path.dirname(importer) : WEB_ROOT;
      const resolved = path.resolve(baseDir, source);
      if (resolved.endsWith(FILTER_MENU_SUFFIX)) return SHARED_FILTER_MENU_VIRTUAL;
      return null;
    },
    load(id) {
      if (id !== SHARED_FILTER_MENU_VIRTUAL) return null;
      return "export default globalThis.__LABMON_V2_SHARED__.FilterMenu;";
    },
  };
}

function baseBuildConfig(entryName, globalName, plugins, rollupOptions) {
  return {
    configFile: false,
    root: WEB_ROOT,
    base: "./",
    logLevel: "warn",
    plugins,
    define: SHARED_DEFINE,
    esbuild: {
      legalComments: "none",
      drop: ["debugger"],
    },
    build: {
      outDir: DIST_DIR,
      emptyOutDir: false,
      sourcemap: false,
      cssCodeSplit: false,
      minify: "esbuild",
      target: "es2022",
      lib: {
        entry: path.resolve(WEB_ROOT, `src/entries/${entryName}.ts`),
        name: globalName,
        formats: ["iife"],
        fileName: () => `${entryName}.js`,
      },
      rollupOptions: {
        ...rollupOptions,
        output: {
          inlineDynamicImports: true,
          compact: true,
          generatedCode: "es2015",
          ...(rollupOptions?.output ?? {}),
        },
      },
    },
  };
}

async function main() {
  rmSync(DIST_DIR, { recursive: true, force: true });
  mkdirSync(DIST_DIR, { recursive: true });

  await build(
    baseBuildConfig(RUNTIME_NAME, "LabmonV2Runtime", [vue()], {}),
  );

  for (const island of ISLANDS) {
    await build(
      baseBuildConfig(
        island.name,
        island.globalName,
        [vue(), externalSharedFilterMenuPlugin()],
        {
          external: ["vue"],
          output: {
            globals: { vue: "__LABMON_VUE__" },
          },
        },
      ),
    );
  }

  const ordered = [RUNTIME_NAME, ...ISLANDS.map((x) => x.name)];
  const entries = {};
  for (const mod of ordered) {
    const file = `${mod}.js`;
    const raw = readFileSync(path.join(DIST_DIR, file));
    entries[mod] = {
      file,
      sha256: createHash("sha256").update(raw).digest("hex"),
    };
  }
  const manifest = {
    entries,
    format: "iife",
    schema_version: 1,
  };
  writeFileSync(
    path.join(DIST_DIR, "manifest.json"),
    `${JSON.stringify(manifest, null, 2)}\n`,
    "utf-8",
  );
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
