import path from "node:path";
import { fileURLToPath } from "node:url";
import vue from "@vitejs/plugin-vue";
import { defineConfig } from "vitest/config";

const WEB_ROOT = path.dirname(fileURLToPath(import.meta.url));

export default defineConfig({
  root: WEB_ROOT,
  plugins: [vue()],
  test: {
    environment: "happy-dom",
    globals: true,
    include: ["tests/**/*.spec.ts"],
  },
});
