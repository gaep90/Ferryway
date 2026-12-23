<script setup lang="ts">
import { Bell, Menu, X } from "@lucide/vue";
import {
  DialogClose,
  DialogContent,
  DialogOverlay,
  DialogPortal,
  DialogRoot,
  DialogTitle,
  DialogTrigger,
} from "reka-ui";
import { onBeforeUnmount, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute } from "vue-router";
import { forgetPref } from "@/lib/storage";
import { usePolling } from "@/lib/polling";
import { ALERTS_BADGE_POLL_MS, useAlertsStore } from "@/stores/alerts";
import BrandMark from "./BrandMark.vue";
import DrawerNav from "./DrawerNav.vue";
import RecoveryHoldBanner from "./RecoveryHoldBanner.vue";
import TopNav from "./TopNav.vue";
import UserMenu from "./UserMenu.vue";

const { t } = useI18n();
const route = useRoute();

// The collapsible sidebar is gone: drop the choice it stored in this browser.
forgetPref("ferryway.sidebar");

// Unread count, shown on the right of the top bar (or on the menu button and the drawer's Alerts
// entry on narrow screens). Background requests never extend the session.
const alertsBadge = useAlertsStore();
usePolling(() => alertsBadge.refresh(true), ALERTS_BADGE_POLL_MS);

// Wide screens get the top bar with drop-down groups, narrow ones a drawer behind a menu button.
// Only one of the two is in the page, so the navigation appears once. Without matchMedia (tests)
// the top bar shows.
const media = typeof window.matchMedia === "function" ? window.matchMedia("(min-width: 64rem)") : null;
const wide = ref(media ? media.matches : true);
function onMedia(event: MediaQueryListEvent) {
  wide.value = event.matches;
  if (event.matches) drawerOpen.value = false;
}
media?.addEventListener("change", onMedia);
onBeforeUnmount(() => media?.removeEventListener("change", onMedia));

const drawerOpen = ref(false);
watch(
  () => route.fullPath,
  () => (drawerOpen.value = false),
);
</script>

<template>
  <div class="flex min-h-screen flex-col">
    <a
      href="#main"
      class="sr-only rounded-md bg-primary px-3 py-2 text-primary-foreground focus:not-sr-only focus:absolute focus:top-2 focus:left-2 focus:z-50"
    >
      {{ t("nav.skip") }}
    </a>

    <header v-if="wide" class="sticky top-0 z-30 border-b border-border bg-card" data-testid="top-bar">
      <div class="mx-auto flex h-16 max-w-7xl items-center gap-6 px-6">
        <RouterLink to="/" class="flex shrink-0 items-center">
          <BrandMark />
        </RouterLink>
        <TopNav class="min-w-0 flex-1" />
        <div class="flex shrink-0 items-center gap-2">
          <RouterLink
            to="/alerts"
            class="relative inline-flex size-10 items-center justify-center rounded-lg text-foreground-soft hover:bg-accent hover:text-foreground"
            data-testid="alerts-link"
          >
            <Bell class="size-5" aria-hidden="true" />
            <span class="sr-only">{{ t("nav.alerts") }}</span>
            <template v-if="alertsBadge.unread > 0">
              <!-- The count is in the link's name too, not only in the badge. -->
              <span
                class="absolute -top-0.5 -right-0.5 min-w-5 rounded-full bg-danger px-1 text-center text-xs leading-5 font-semibold text-danger-foreground tabular-nums ring-2 ring-card"
                aria-hidden="true"
                data-testid="alerts-badge"
              >
                {{ alertsBadge.unread > 99 ? "99+" : alertsBadge.unread }}
              </span>
              <span class="sr-only" data-testid="alerts-unread">, {{ t("alerts.unreadBadge", { count: alertsBadge.unread }) }}</span>
            </template>
          </RouterLink>
          <UserMenu in-bar />
        </div>
      </div>
    </header>

    <DialogRoot v-else v-model:open="drawerOpen">
      <!-- The trigger is the menu button, so focus goes back to it when the drawer closes. -->
      <header class="sticky top-0 z-30 flex items-center gap-3 border-b border-border bg-card px-4 py-2">
        <DialogTrigger as-child>
          <button
            type="button"
            class="relative inline-flex size-10 items-center justify-center rounded-lg text-foreground-soft hover:bg-accent"
            :aria-label="alertsBadge.unread > 0 ? t('nav.openMenuUnread', { count: alertsBadge.unread }) : t('nav.openMenu')"
            data-testid="menu-open"
          >
            <Menu class="size-5" aria-hidden="true" />
            <!-- Unread alerts wait behind the menu: a dot here, the count in the button's name. -->
            <span
              v-if="alertsBadge.unread > 0"
              class="absolute top-1.5 right-1.5 size-2.5 rounded-full bg-danger ring-2 ring-card"
              aria-hidden="true"
              data-testid="menu-alerts-dot"
            />
          </button>
        </DialogTrigger>
        <RouterLink to="/" class="flex items-center">
          <BrandMark />
        </RouterLink>
      </header>
      <DialogPortal>
        <DialogOverlay class="fixed inset-0 z-40 bg-overlay" />
        <DialogContent
          class="fixed inset-y-0 left-0 z-50 flex w-72 max-w-[85vw] flex-col border-r border-border bg-card text-foreground shadow-2xl data-[state=open]:animate-[fw-drawer-in_160ms_ease-out] motion-reduce:animate-none"
          :aria-describedby="undefined"
          data-testid="drawer"
        >
          <div class="flex items-center justify-between gap-2 px-4 pt-3 pb-1">
            <DialogTitle class="flex items-center gap-2.5 text-lg font-semibold" data-testid="drawer-title">
              <!-- One text node for the accessible name ("Ferryway menu"): the wordmark is decorative here. -->
              <BrandMark decorative />
              <span class="sr-only">{{ t("nav.menuTitle", { app: t("app.name") }) }}</span>
            </DialogTitle>
            <DialogClose
              class="inline-flex size-10 items-center justify-center rounded-lg text-muted-foreground hover:bg-accent"
              :aria-label="t('nav.closeMenu')"
              data-testid="menu-close"
            >
              <X class="size-5" aria-hidden="true" />
            </DialogClose>
          </div>
          <div class="min-h-0 flex-1 overflow-y-auto">
            <!-- Also for the page already shown: its address does not change. -->
            <DrawerNav @navigate="drawerOpen = false" />
          </div>
          <div class="border-t border-border p-2">
            <UserMenu />
          </div>
        </DialogContent>
      </DialogPortal>
    </DialogRoot>

    <main id="main" class="min-w-0 flex-1">
      <div class="mx-auto max-w-7xl px-4 py-6 sm:px-6 sm:py-8">
        <RecoveryHoldBanner />
        <slot />
      </div>
    </main>
  </div>
</template>
