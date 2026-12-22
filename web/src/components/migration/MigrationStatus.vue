<script setup lang="ts">
// The first panel of a migration's page: what is going on, where the stack is and whether it
// runs, why it stopped, what to do next. The title takes the focus after an action of the user
// (`focus()`), when the button that was pressed is gone.
import { CircleAlert, CircleCheck, CirclePause, CirclePlay, Info, LoaderCircle, TriangleAlert } from "@lucide/vue";
import { computed, ref } from "vue";
import { useI18n } from "vue-i18n";
import { situationOf, type MigrationDetail } from "@/lib/migrations";
import { situationLine, statusOf, type Line, type StatusFormat } from "@/lib/migrationStatus";

const props = defineProps<{
  migration: MigrationDetail;
  names: { from: string; to: string; stack: string };
  fmt: StatusFormat;
  now: number;
  live: boolean;
  /** Administrators see what to do next; observers only what is going on. */
  admin: boolean;
}>();
const { t, te } = useI18n();

const status = computed(() => statusOf(props.migration, props.names, props.fmt, props.now));
const where = computed(() => situationLine(props.migration, props.names, props.fmt, props.now));
const running = computed(() => ["onOld", "onNew"].includes(situationOf(props.migration) ?? ""));
const styles = {
  neutral: { icon: Info, cls: "border-border bg-card", ink: "text-muted-foreground" },
  info: { icon: Info, cls: "border-info-line bg-card", ink: "text-info-ink" },
  success: { icon: CircleCheck, cls: "border-success-line bg-card", ink: "text-success-ink" },
  warning: { icon: TriangleAlert, cls: "border-warning-line bg-card", ink: "text-warning-ink" },
  danger: { icon: CircleAlert, cls: "border-danger-line bg-card", ink: "text-danger-ink" },
};
const style = computed(() => styles[status.value.tone]);
function text(line: Line): string {
  if (te(line.key)) return t(line.key, line.params ?? {});
  return t("migration.failures.other", { code: line.params?.code ?? "" });
}

const title = ref<HTMLElement | null>(null);
defineExpose({ focus: () => title.value?.focus() });
</script>

<template>
  <section
    :class="['space-y-3 rounded-xl border-2 p-4 sm:p-5', style.cls]"
    aria-labelledby="migration-status-title"
    data-testid="migration-status"
    :data-tone="status.tone"
  >
    <div class="flex items-start gap-3">
      <LoaderCircle v-if="live" class="mt-1 size-5 shrink-0 animate-spin text-info-ink motion-reduce:animate-none" aria-hidden="true" />
      <component :is="style.icon" v-else :class="['mt-1 size-5 shrink-0', style.ink]" aria-hidden="true" />
      <div class="min-w-0 flex-1 space-y-2 text-sm">
        <h2 id="migration-status-title" ref="title" tabindex="-1" class="text-lg font-semibold break-words outline-none focus-visible:underline" data-testid="migration-status-title">
          {{ text(status.title) }}
        </h2>
        <p v-if="where" class="flex items-start gap-2 font-medium" data-testid="migration-situation">
          <component :is="running ? CirclePlay : CirclePause" :class="['mt-0.5 size-4 shrink-0', running ? 'text-success-ink' : 'text-warning-ink']" aria-hidden="true" />
          <span class="min-w-0 break-words">{{ text(where) }}</span>
        </p>
        <p v-if="status.reason" class="break-words" data-testid="migration-reason">{{ text(status.reason) }}</p>
        <p v-for="line in status.lines" :key="line.key" class="break-words" :data-testid="`status-${line.key.split('.').pop()}`">{{ text(line) }}</p>
        <slot />
      </div>
    </div>
    <div v-if="admin && status.next.length" id="migration-next" class="space-y-1 border-t border-border pt-3 text-sm" data-testid="migration-next">
      <h3 class="font-semibold">{{ t("migration.status.nextTitle") }}</h3>
      <ol v-if="status.next.length > 1" class="list-decimal space-y-1 pl-5">
        <li v-for="line in status.next" :key="line.key" class="break-words">{{ text(line) }}</li>
      </ol>
      <p v-else class="break-words">{{ text(status.next[0]!) }}</p>
    </div>
    <slot name="actions" />
  </section>
</template>
