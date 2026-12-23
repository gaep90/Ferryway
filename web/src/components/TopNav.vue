<script setup lang="ts">
import { ChevronDown } from "@lucide/vue";
import { computed, nextTick, onBeforeUnmount, onMounted, ref, useId, watch } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute, useRouter } from "vue-router";
import { currentState, visibleNav, type VisibleItem } from "@/lib/navigation";
import { useAuthStore } from "@/stores/auth";

// The navigation of the top bar on wide screens: Overview, then one button per group opening a
// list of its pages (disclosure pattern: button with aria-expanded, links in the list). Only one
// list is open at a time. Keyboard: Arrow Down/Up opens a list and moves in it, Home/End jump,
// Escape closes it and puts focus back on its button, Arrow Left/Right move between the top-level
// entries. A click outside, leaving with Tab and any navigation close it.

const { t } = useI18n();
const auth = useAuthStore();
const route = useRoute();
const router = useRouter();
const baseId = useId();

const groups = computed(() => visibleNav(router, auth.isAdmin));
const open = ref<number | null>(null);
const root = ref<HTMLElement | null>(null);

/** "work" for "nav.groups.work": names the group's test ids. */
function key(label: string): string {
  return label.split(".").pop() ?? label;
}

function groupActive(items: VisibleItem[]): boolean {
  return items.some((item) => currentState(item, route.path) !== undefined);
}

function button(gi: number): HTMLElement | null {
  return document.getElementById(`${baseId}-b${gi}`);
}

function links(gi: number): HTMLElement[] {
  return [...(document.getElementById(`${baseId}-p${gi}`)?.querySelectorAll<HTMLElement>("a") ?? [])];
}

function close(focusButton = false) {
  const was = open.value;
  open.value = null;
  if (focusButton && was !== null) button(was)?.focus();
}

function toggle(gi: number) {
  open.value = open.value === gi ? null : gi;
}

async function openAndFocus(gi: number, which: "first" | "last") {
  open.value = gi;
  await nextTick();
  const list = links(gi);
  list[which === "first" ? 0 : list.length - 1]?.focus();
}

/** Arrow Left/Right between the top-level entries (Overview link and group buttons). */
function moveTopLevel(from: EventTarget | null, step: 1 | -1) {
  const entries = [...(root.value?.querySelectorAll<HTMLElement>("[data-top-level]") ?? [])];
  const i = entries.indexOf(from as HTMLElement);
  if (i < 0) return;
  close();
  entries[(i + step + entries.length) % entries.length]?.focus();
}

function onButtonKey(event: KeyboardEvent, gi: number) {
  if (event.key === "ArrowDown" || event.key === "ArrowUp") {
    event.preventDefault();
    void openAndFocus(gi, event.key === "ArrowDown" ? "first" : "last");
  } else if (event.key === "Escape" && open.value === gi) {
    event.preventDefault();
    close(true);
  } else if (event.key === "ArrowRight" || event.key === "ArrowLeft") {
    event.preventDefault();
    moveTopLevel(event.currentTarget, event.key === "ArrowRight" ? 1 : -1);
  }
}

function onTopLinkKey(event: KeyboardEvent) {
  if (event.key === "ArrowRight" || event.key === "ArrowLeft") {
    event.preventDefault();
    moveTopLevel(event.currentTarget, event.key === "ArrowRight" ? 1 : -1);
  }
}

function onPanelKey(event: KeyboardEvent, gi: number) {
  const list = links(gi);
  const i = list.indexOf(document.activeElement as HTMLElement);
  let next: HTMLElement | undefined;
  if (event.key === "ArrowDown") next = list[(i + 1) % list.length];
  else if (event.key === "ArrowUp") next = list[(i - 1 + list.length) % list.length];
  else if (event.key === "Home") next = list[0];
  else if (event.key === "End") next = list[list.length - 1];
  else if (event.key === "Escape") {
    event.preventDefault();
    close(true);
    return;
  } else return;
  event.preventDefault();
  next?.focus();
}

/** Focus leaving a group (Tab past its last link, or elsewhere) closes its list. */
function onFocusOut(event: FocusEvent, gi: number) {
  const container = (event.currentTarget as HTMLElement | null) ?? null;
  const to = event.relatedTarget as Node | null;
  if (open.value === gi && to && container && !container.contains(to)) open.value = null;
}

function onPointerDown(event: PointerEvent | MouseEvent) {
  if (open.value !== null && root.value && !root.value.contains(event.target as Node)) open.value = null;
}

onMounted(() => document.addEventListener("pointerdown", onPointerDown));
onBeforeUnmount(() => document.removeEventListener("pointerdown", onPointerDown));
watch(
  () => route.fullPath,
  () => (open.value = null),
);
</script>

<template>
  <nav ref="root" :aria-label="t('nav.mainLabel')" data-testid="top-nav">
    <ul class="flex items-center gap-1">
      <template v-for="(group, gi) in groups" :key="group.label ?? 'top'">
        <!-- Ungrouped entries (Overview) are plain links. -->
        <template v-if="!group.label">
          <li v-for="item in group.items" :key="item.name">
            <RouterLink
              :to="item.path"
              :aria-current="currentState(item, route.path)"
              :data-testid="`nav-${item.name}`"
              data-top-level
              :class="[
                'flex items-center rounded-lg px-3 py-2 font-heading text-sm font-medium transition-colors',
                currentState(item, route.path) ? 'bg-primary-soft text-primary-ink' : 'text-foreground-soft hover:bg-accent hover:text-foreground',
              ]"
              @keydown="onTopLinkKey"
            >
              {{ t(item.label) }}
            </RouterLink>
          </li>
        </template>
        <li v-else class="relative" @focusout="onFocusOut($event, gi)">
          <button
            :id="`${baseId}-b${gi}`"
            type="button"
            :aria-expanded="open === gi"
            :aria-controls="`${baseId}-p${gi}`"
            :data-active="groupActive(group.items) || undefined"
            :data-testid="`navgroup-${key(group.label)}`"
            data-top-level
            :class="[
              'flex items-center gap-1 rounded-lg px-3 py-2 font-heading text-sm font-medium transition-colors',
              groupActive(group.items) ? 'bg-primary-soft text-primary-ink' : 'text-foreground-soft hover:bg-accent hover:text-foreground',
              open === gi && !groupActive(group.items) ? 'bg-accent text-foreground' : '',
            ]"
            @click="toggle(gi)"
            @keydown="onButtonKey($event, gi)"
          >
            {{ t(group.label) }}
            <ChevronDown
              :class="['size-4 transition-transform motion-reduce:transition-none', open === gi ? 'rotate-180' : '']"
              aria-hidden="true"
            />
          </button>
          <ul
            v-show="open === gi"
            :id="`${baseId}-p${gi}`"
            class="absolute top-full left-0 z-40 mt-2 w-60 space-y-0.5 rounded-xl border border-border bg-card p-1.5 text-foreground shadow-xl"
            :data-testid="`navpanel-${key(group.label)}`"
            @keydown="onPanelKey($event, gi)"
          >
            <li v-for="item in group.items" :key="item.name">
              <RouterLink
                :to="item.path"
                :aria-current="currentState(item, route.path)"
                :data-testid="`nav-${item.name}`"
                @click="open = null"
                :class="[
                  'relative flex items-center gap-3 rounded-lg px-3 py-2 text-sm transition-colors',
                  currentState(item, route.path)
                    ? 'bg-primary-soft font-semibold text-primary-ink before:absolute before:inset-y-1.5 before:-left-1.5 before:w-1 before:rounded-r-full before:bg-primary'
                    : 'text-foreground-soft hover:bg-accent hover:text-foreground focus-visible:bg-accent',
                ]"
              >
                <component :is="item.icon" class="size-[1.125rem] shrink-0" aria-hidden="true" />
                <span class="min-w-0 flex-1 truncate">{{ t(item.label) }}</span>
              </RouterLink>
            </li>
          </ul>
        </li>
      </template>
    </ul>
  </nav>
</template>
