import { createPinia } from "pinia";
import { createApp } from "vue";
import { setUnauthorizedHandler } from "./api/client";
import App from "./App.vue";
import { createAppI18n, detectLocale } from "./i18n";
import { initTheme } from "./lib/theme";
import { createAppRouter } from "./router";
import { useAuthStore } from "./stores/auth";
import "./style.css";

initTheme();
const locale = detectLocale();
document.documentElement.lang = locale;

const pinia = createPinia();
const router = createAppRouter();
const app = createApp(App).use(pinia).use(router).use(createAppI18n(locale));

// A 401 from the API means the session ended: drop local state and ask to sign in again.
setUnauthorizedHandler(() => {
  useAuthStore(pinia).clear();
  const current = router.currentRoute.value;
  if (current.name !== "login") {
    void router.push({ name: "login", query: { redirect: current.fullPath, expired: "1" } });
  }
});

void router.isReady().then(() => app.mount("#app"));
