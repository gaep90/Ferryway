<script setup lang="ts">
import { computed, useId } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute, useRouter } from "vue-router";
import { currentState, visibleNav } from "@/lib/navigation";
import CollapsedHint from "./CollapsedHint.vue";
import { useAuthStore } from "@/stores/auth";

withDefaults(defineProps<{ collapsed?: boolean }>(), { collapsed: false });

const { t } = useI18n();
const auth = useAuthStore();
const route = useRoute();
const router = useRouter();
const baseId = useId();

const groups = computed(() => visibleNav(router, auth.isAdmin));
</script>

<template>
  <nav :aria-label="t('nav.mainLabel')" class="flex flex-col gap-4 px-2 py-3" data-testid="sidebar-nav">
    <div
      v-for="(group, gi) in groups"
      :key="group.label ?? 'top'"
      :role="group.label ? 'group' : undefined"
      :aria-labelledby="group.label ? `${baseId}-g${gi}` : undefined"
    >
      <template v-if="group.label">
        <p
          :id="`${baseId}-g${gi}`"
          :class="[
            'mb-1 px-3 text-xs font-semibold tracking-wide text-muted-foreground uppercase',
            collapsed ? 'sr-only' : '',
          ]"
        >
          {{ t(group.label) }}
        </p>
        <div v-if="collapsed" class="mx-3 mb-2 border-t border-border" aria-hidden="true" />
      </template>
      <ul class="space-y-0.5">
        <li v-for="item in group.items" :key="item.name">
          <CollapsedHint :label="t(item.label)" :enabled="collapsed">
            <RouterLink
              :to="item.path"
              :aria-current="currentState(item, route.path)"
              :data-testid="`nav-${item.name}`"
              :class="[
                'relative flex items-center gap-3 rounded-lg py-2 text-sm transition-colors',
                collapsed ? 'justify-center px-2' : 'px-3',
                currentState(item, route.path)
                  ? 'bg-primary-soft font-semibold text-primary-ink before:absolute before:inset-y-1.5 before:-left-2 before:w-1 before:rounded-r-full before:bg-primary'
                  : 'text-foreground-soft hover:bg-accent hover:text-foreground',
              ]"
            >
              <component :is="item.icon" class="size-[1.125rem] shrink-0" aria-hidden="true" />
              <span :class="collapsed ? 'sr-only' : 'truncate'">{{ t(item.label) }}</span>
            </RouterLink>
          </CollapsedHint>
        </li>
      </ul>
    </div>
  </nav>
</template>
