<script setup lang="ts">
import { Activity, HardDrive, Layers, LayoutDashboard, LogOut, ScrollText, Server, Settings, Users } from "@lucide/vue";
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import { useRouter } from "vue-router";
import { useAuthStore } from "@/stores/auth";
import BrandMark from "./BrandMark.vue";
import RoleBadge from "./RoleBadge.vue";
import ThemeToggle from "./ThemeToggle.vue";

const { t } = useI18n();
const auth = useAuthStore();
const router = useRouter();

const links = computed(() =>
  [
    { to: "/", label: t("nav.overview"), icon: LayoutDashboard, show: true, exact: true },
    { to: "/nodes", label: t("nav.nodes"), icon: Server, show: true, exact: true },
    { to: "/stacks", label: t("nav.stacks"), icon: Layers, show: true, exact: false },
    { to: "/destinations", label: t("destinations.nav"), icon: HardDrive, show: true, exact: true },
    { to: "/activity", label: t("activity.nav"), icon: Activity, show: true, exact: false },
    { to: "/users", label: t("nav.users"), icon: Users, show: true, exact: true },
    { to: "/audit", label: t("nav.audit"), icon: ScrollText, show: auth.isAdmin, exact: true },
    { to: "/settings", label: t("nav.settings"), icon: Settings, show: true, exact: true },
  ].filter((l) => l.show),
);

const activeClass =
  "bg-teal-50 font-semibold text-teal-900 ring-1 ring-teal-200 ring-inset dark:bg-teal-950/60 dark:text-teal-100 dark:ring-teal-800";

async function signOut() {
  await auth.logout();
  await router.push({ name: "login", query: { signedOut: "1" } });
}
</script>

<template>
  <div class="min-h-screen">
    <a
      href="#main"
      class="sr-only rounded-md bg-teal-700 px-3 py-2 text-white focus:not-sr-only focus:absolute focus:top-2 focus:left-2 focus:z-50"
    >
      {{ t("nav.skip") }}
    </a>
    <header class="border-b border-zinc-200 bg-white dark:border-zinc-800 dark:bg-zinc-900">
      <div class="mx-auto flex max-w-6xl flex-wrap items-center gap-x-6 gap-y-2 px-4 py-2.5">
        <RouterLink to="/" class="flex items-center gap-2 font-semibold">
          <BrandMark />
          <span class="text-lg">{{ t("app.name") }}</span>
        </RouterLink>
        <nav :aria-label="t('nav.mainLabel')" class="order-3 -mx-1 w-full overflow-x-auto sm:order-none sm:w-auto">
          <ul class="flex gap-1">
            <li v-for="link in links" :key="link.to">
              <RouterLink
                :to="link.to"
                class="flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-sm whitespace-nowrap text-zinc-700 hover:bg-zinc-100 dark:text-zinc-300 dark:hover:bg-zinc-800"
                :exact-active-class="link.exact ? activeClass : ''"
                :active-class="link.exact ? '' : activeClass"
              >
                <component :is="link.icon" class="size-4" aria-hidden="true" />
                {{ link.label }}
              </RouterLink>
            </li>
          </ul>
        </nav>
        <div class="ml-auto flex items-center gap-2">
          <span v-if="auth.user" class="hidden items-center gap-2 text-sm md:flex">
            <span>{{ t("account.signedInAs", { user: auth.user.username }) }}</span>
            <RoleBadge :role="auth.user.role" />
          </span>
          <ThemeToggle />
          <button
            type="button"
            class="inline-flex items-center gap-1.5 rounded-lg px-2 py-1.5 text-sm text-zinc-700 hover:bg-zinc-200/60 dark:text-zinc-300 dark:hover:bg-zinc-800"
            @click="signOut"
          >
            <LogOut class="size-4" aria-hidden="true" />
            {{ t("common.signOut") }}
          </button>
        </div>
      </div>
    </header>
    <main id="main" class="mx-auto max-w-6xl px-4 py-6 sm:py-8">
      <slot />
    </main>
  </div>
</template>
