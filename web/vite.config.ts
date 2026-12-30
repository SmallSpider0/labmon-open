import { createHash } from "node:crypto";
import { mkdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import vue from "@vitejs/plugin-vue";
import { defineConfig, type Plugin } from "vite";

const WEB_ROOT = path.dirname(fileURLToPath(import.meta.url));
const REPO_ROOT = path.resolve(WEB_ROOT, "..");
const DIST_DIR = path.resolve(REPO_ROOT, "labmon/web_dist");
const DEV_BACKEND = process.env.LABMON_DEV_BACKEND || "http://127.0.0.1:8799";

function deterministicManifestPlugin(): Plugin {
  return {
    name: "labmon-web-dist-manifest",
    apply: "build",
    closeBundle() {
      const target = path.join(DIST_DIR, "v2-log.js");
      const raw = readFileSync(target);
      const sha256 = createHash("sha256").update(raw).digest("hex");
      const manifest = {
        entries: {
          "v2-log": {
            file: "v2-log.js",
            sha256,
          },
        },
        format: "iife",
        schema_version: 1,
      };
      mkdirSync(DIST_DIR, { recursive: true });
      writeFileSync(
        path.join(DIST_DIR, "manifest.json"),
        `${JSON.stringify(manifest, null, 2)}\n`,
        "utf-8",
      );
    },
  };
}

export default defineConfig({
  root: WEB_ROOT,
  base: "./",
  plugins: [vue(), deterministicManifestPlugin()],
  define: {
    __VUE_OPTIONS_API__: "false",
    __VUE_PROD_DEVTOOLS__: "false",
    __VUE_PROD_HYDRATION_MISMATCH_DETAILS__: "false",
    "process.env.NODE_ENV": '"production"',
  },
  esbuild: {
    legalComments: "none",
    drop: ["debugger"],
  },
  build: {
    outDir: DIST_DIR,
    emptyOutDir: true,
    sourcemap: false,
    cssCodeSplit: false,
    minify: "esbuild",
    target: "es2022",
    lib: {
      entry: path.resolve(WEB_ROOT, "src/entries/v2-log.ts"),
      name: "LabmonV2Log",
      formats: ["iife"],
      fileName: () => "v2-log.js",
    },
    rollupOptions: {
      output: {
        inlineDynamicImports: true,
        compact: true,
        generatedCode: "es2015",
      },
    },
  },
  server: {
    port: 5173,
    strictPort: true,
    fs: {
      allow: [REPO_ROOT],
    },
    proxy: {
      "/api": { target: DEV_BACKEND, changeOrigin: true },
      "/overview.json": { target: DEV_BACKEND, changeOrigin: true },
      "/records.json": { target: DEV_BACKEND, changeOrigin: true },
      "/p": { target: DEV_BACKEND, changeOrigin: true },
      "/assets": { target: DEV_BACKEND, changeOrigin: true },
      "/collect": { target: DEV_BACKEND, changeOrigin: true },
      "/login": { target: DEV_BACKEND, changeOrigin: true },
    },
  },
});
