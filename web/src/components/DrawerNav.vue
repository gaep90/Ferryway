<script setup lang="ts">
import { computed, useId } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute, useRouter } from "vue-router";
import { currentState, visibleNav } from "@/lib/navigation";
import { useAlertsStore } from "@/stores/alerts";
import { useAuthStore } from "@/stores/auth";

// The navigation of the drawer on narrow screens: the same groups as the top bar, as headed lists.
const { t } = useI18n();
const auth = useAuthStore();
const route = useRoute();
const router = useRouter();
const baseId = useId();

const alerts = useAlertsStore();
const groups = computed(() => visibleNav(router, auth.isAdmin));

/** Unread alerts shown on the Alerts entry (polled by the shell); 0 shows nothing. */
function unread(name: string): number {
  return name === "alerts" ? alerts.unread : 0;
}

const emit = defineEmits<{ navigate: [] }>();
</script>

<template>
  <nav :aria-label="t('nav.mainLabel')" class="flex flex-col gap-4 px-2 py-3" data-testid="drawer-nav">
    <div
      v-for="(group, gi) in groups"
      :key="group.label ?? 'top'"
      :role="group.label ? 'group' : undefined"
      :aria-labelledby="group.label ? `${baseId}-g${gi}` : undefined"
    >
      <p v-if="group.label" :id="`${baseId}-g${gi}`" class="mb-1 px-3 text-xs font-semibold tracking-wide text-muted-foreground uppercase">
        {{ t(group.label) }}
      </p>
      <ul class="space-y-0.5">
        <li v-for="item in group.items" :key="item.name">
          <RouterLink
            :to="item.path"
            :aria-current="currentState(item, route.path)"
            :data-testid="`nav-${item.name}`"
            @click="emit('navigate')"
            :class="[
              'relative flex items-center gap-3 rounded-lg px-3 py-2 text-sm transition-colors',
              currentState(item, route.path)
                ? 'bg-primary-soft font-semibold text-primary-ink before:absolute before:inset-y-1.5 before:-left-2 before:w-1 before:rounded-r-full before:bg-primary'
                : 'text-foreground-soft hover:bg-accent hover:text-foreground',
            ]"
          >
            <component :is="item.icon" class="size-[1.125rem] shrink-0" aria-hidden="true" />
            <span class="min-w-0 flex-1 truncate">{{ t(item.label) }}</span>
            <template v-if="unread(item.name) > 0">
              <span
                class="ml-auto min-w-5 shrink-0 rounded-full bg-danger px-1.5 text-center text-xs leading-5 font-semibold text-danger-foreground tabular-nums"
                aria-hidden="true"
                data-testid="alerts-badge"
              >
                {{ unread(item.name) > 99 ? "99+" : unread(item.name) }}
              </span>
              <span class="sr-only" data-testid="alerts-unread">, {{ t("alerts.unreadBadge", { count: unread(item.name) }) }}</span>
            </template>
          </RouterLink>
        </li>
      </ul>
    </div>
  </nav>
</template>
