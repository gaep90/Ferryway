<script setup lang="ts">
import { Menu, PanelLeftClose, PanelLeftOpen, X } from "@lucide/vue";
import {
  DialogClose,
  DialogContent,
  DialogOverlay,
  DialogPortal,
  DialogRoot,
  DialogTitle,
  DialogTrigger,
  TooltipProvider,
} from "reka-ui";
import { onBeforeUnmount, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute } from "vue-router";
import { readSidebarCollapsed, writeSidebarCollapsed } from "@/lib/navigation";
import { usePolling } from "@/lib/polling";
import { ALERTS_BADGE_POLL_MS, useAlertsStore } from "@/stores/alerts";
import BrandMark from "./BrandMark.vue";
import CollapsedHint from "./CollapsedHint.vue";
import RecoveryHoldBanner from "./RecoveryHoldBanner.vue";
import SidebarNav from "./SidebarNav.vue";
import UserMenu from "./UserMenu.vue";

const { t } = useI18n();
const route = useRoute();

// Unread count of the Alerts entry. Polled here, not in the navigation, because the drawer's
// navigation exists only while it is open. Background requests never extend the session.
const alertsBadge = useAlertsStore();
usePolling(() => alertsBadge.refresh(true), ALERTS_BADGE_POLL_MS);

// Wide screens get the fixed sidebar, narrow ones a drawer behind a menu button. Only one of the
// two is in the page, so the navigation appears once. Without matchMedia (tests) the sidebar shows.
const media = typeof window.matchMedia === "function" ? window.matchMedia("(min-width: 64rem)") : null;
const wide = ref(media ? media.matches : true);
function onMedia(event: MediaQueryListEvent) {
  wide.value = event.matches;
  if (event.matches) drawerOpen.value = false;
}
media?.addEventListener("change", onMedia);
onBeforeUnmount(() => media?.removeEventListener("change", onMedia));

const collapsed = ref(readSidebarCollapsed());
function toggleCollapsed() {
  collapsed.value = !collapsed.value;
  writeSidebarCollapsed(collapsed.value);
}

const drawerOpen = ref(false);
watch(
  () => route.fullPath,
  () => (drawerOpen.value = false),
);
</script>

<template>
  <!-- One provider for the collapsed-sidebar hints, so moving between icons shows names at once. -->
  <TooltipProvider :delay-duration="200">
    <div class="min-h-screen lg:flex">
      <a
        href="#main"
        class="sr-only rounded-md bg-primary px-3 py-2 text-primary-foreground focus:not-sr-only focus:absolute focus:top-2 focus:left-2 focus:z-50"
      >
        {{ t("nav.skip") }}
      </a>

      <aside
        v-if="wide"
        id="fw-sidebar"
        :class="[
          'sticky top-0 z-30 flex h-screen shrink-0 flex-col border-r border-border bg-card transition-[width] duration-150 motion-reduce:transition-none',
          collapsed ? 'w-16' : 'w-60',
        ]"
        data-testid="sidebar"
        :data-collapsed="collapsed"
      >
        <CollapsedHint :label="t('app.name')" :enabled="collapsed">
          <RouterLink
            to="/"
            :class="['flex items-center gap-2.5 px-4 pt-4 pb-2 font-semibold', collapsed ? 'justify-center px-2' : '']"
            :aria-label="collapsed ? t('app.name') : undefined"
          >
            <BrandMark />
            <span v-if="!collapsed" class="text-lg">{{ t("app.name") }}</span>
          </RouterLink>
        </CollapsedHint>
        <div class="min-h-0 flex-1 overflow-y-auto">
          <SidebarNav :collapsed="collapsed" />
        </div>
        <div class="space-y-1 border-t border-border p-2">
          <!-- The label says what the button does next; the sidebar itself never hides. -->
          <CollapsedHint :label="t('nav.expand')" :enabled="collapsed">
            <button
              type="button"
              :class="[
                'flex w-full items-center gap-3 rounded-lg px-3 py-2 text-sm text-muted-foreground hover:bg-accent hover:text-foreground',
                collapsed ? 'justify-center px-2' : '',
              ]"
              data-testid="sidebar-toggle"
              @click="toggleCollapsed"
            >
              <PanelLeftOpen v-if="collapsed" class="size-[1.125rem] shrink-0" aria-hidden="true" />
              <PanelLeftClose v-else class="size-[1.125rem] shrink-0" aria-hidden="true" />
              <span :class="collapsed ? 'sr-only' : ''">{{ collapsed ? t("nav.expand") : t("nav.collapse") }}</span>
            </button>
          </CollapsedHint>
          <UserMenu :collapsed="collapsed" />
        </div>
      </aside>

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
          <RouterLink to="/" class="flex items-center gap-2 font-semibold">
            <BrandMark />
            <span class="text-lg">{{ t("app.name") }}</span>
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
                <BrandMark />
                <!-- One text node for the accessible name ("Ferryway menu"): no reliance on whitespace between spans. -->
                <span aria-hidden="true">{{ t("app.name") }}</span>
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
              <SidebarNav />
            </div>
            <div class="border-t border-border p-2">
              <UserMenu />
            </div>
          </DialogContent>
        </DialogPortal>
      </DialogRoot>

      <main id="main" class="min-w-0 flex-1">
        <div class="mx-auto max-w-6xl px-4 py-6 sm:px-6 sm:py-8">
          <RecoveryHoldBanner />
          <slot />
        </div>
      </main>
    </div>
  </TooltipProvider>
</template>
