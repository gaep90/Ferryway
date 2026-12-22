import { fileURLToPath, URL } from "node:url";
import tailwindcss from "@tailwindcss/vite";
import vue from "@vitejs/plugin-vue";
import { configDefaults, defineConfig } from "vitest/config";

export default defineConfig({
  plugins: [vue(), tailwindcss()],
  resolve: { alias: { "@": fileURLToPath(new URL("./src", import.meta.url)) } },
  // vue-i18n feature flags (https://vue-i18n.intlify.dev/guide/advanced/optimization):
  // Composition API only, no devtools hooks in production.
  define: {
    __VUE_I18N_FULL_INSTALL__: true,
    __VUE_I18N_LEGACY_API__: false,
    __INTLIFY_PROD_DEVTOOLS__: false,
  },
  // Brand SVGs stay separate files (cached by the browser, fetched only where shown), never
  // data: URLs inside the JavaScript.
  build: { assetsInlineLimit: (file) => (file.endsWith(".svg") ? false : undefined) },
  server: { proxy: { "/api": "http://localhost:8080" } },
  // web/e2e holds the Playwright browser test (./dev e2e-ui), not unit tests.
  test: {
    environment: "jsdom",
    exclude: [...configDefaults.exclude, "e2e/**"],
    // A test's budget is its own CPU work (mounting views, rendering lists, fake timers): 2 to
    // 3.3 s for the slowest ones alone, over the 5 s default when the machine is shared (load
    // average 15 to 19 on 6 CPUs, 16 Dec: alerts "keeps older pages", nodes "expired command").
    // A test that waits on something that never comes still fails, at 15 s.
    testTimeout: 15_000,
  },
});
