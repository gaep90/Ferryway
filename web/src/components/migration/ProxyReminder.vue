<script setup lang="ts">
// The reverse-proxy reminder after the switch (a reminder only, decision of 1 Dec): the old and
// the new address with copy buttons, the ports, and what to change. An address Ferryway does
// not know is said so; the sentence then names the nodes.
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import CopyButton from "@/components/CopyButton.vue";
import { reminderLines, type MigrationDetail } from "@/lib/migrations";

const props = defineProps<{ migration: MigrationDetail; from: string; to: string }>();
const { t } = useI18n();

const a = computed(() => props.migration.addresses);
const ports = computed(() => (a.value?.ports ?? []).map((p) => `${p.port}/${p.protocol}`).join(", "));
const lines = computed(() => reminderLines(props.migration, { from: props.from, to: props.to }));
const columns = computed(() => [
  { key: "old", node: props.from, address: a.value?.old_address ?? null, ports: ports.value },
  { key: "new", node: props.to, address: a.value?.new_address ?? null, ports: ports.value ? t("migration.proxy.samePorts") : "" },
]);
</script>

<template>
  <section class="space-y-2 rounded-xl border border-border bg-card p-4 text-sm" aria-labelledby="proxy-title" data-testid="proxy-reminder">
    <h3 id="proxy-title" class="text-base font-semibold">{{ t("migration.proxy.title") }}</h3>
    <div v-if="a && a.ports.length" class="grid gap-3 sm:grid-cols-2">
      <dl v-for="col in columns" :key="col.key" class="space-y-1 rounded-lg border border-border p-3" :data-testid="`proxy-${col.key}`">
        <p class="font-medium">{{ t(`migration.proxy.columns.${col.key}`) }}</p>
        <div>
          <dt class="text-muted-foreground">{{ t("migration.proxy.rows.node") }}</dt>
          <dd class="break-all">{{ col.node }}</dd>
        </div>
        <div>
          <dt class="text-muted-foreground">{{ t("migration.proxy.rows.address") }}</dt>
          <dd v-if="col.address" class="flex flex-wrap items-center gap-2">
            <span class="font-mono break-all">{{ col.address }}</span>
            <CopyButton :text="col.address" />
          </dd>
          <dd v-else class="text-muted-foreground">{{ t("migration.proxy.unknown") }}</dd>
        </div>
        <div>
          <dt class="text-muted-foreground">{{ t("migration.proxy.rows.ports") }}</dt>
          <dd class="font-mono break-all">{{ col.ports }}</dd>
        </div>
      </dl>
    </div>
    <p v-for="line in lines" :key="line.key" :data-testid="`proxy-line-${line.key.split('.').pop()}`">{{ t(line.key, line.params) }}</p>
    <p v-if="a && a.ports.length" class="text-xs text-muted-foreground">{{ t("migration.proxy.addressHelp") }}</p>
  </section>
</template>
