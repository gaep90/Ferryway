<script setup lang="ts">
// Objects of a node by kind (containers, volumes, networks, images, folders), as a list of
// groups: what a migration made, left, removes or keeps.
import { useI18n } from "vue-i18n";

export interface ObjectGroup {
  kind: "containers" | "volumes" | "networks" | "images" | "binds";
  items: { name: string; note?: string }[];
}
defineProps<{ groups: ObjectGroup[] }>();
const { t } = useI18n();
</script>

<template>
  <dl class="space-y-2 text-sm">
    <div v-for="g in groups" :key="g.kind" class="sm:flex sm:gap-3">
      <dt class="shrink-0 text-muted-foreground sm:w-32">{{ t(`migration.prepared.kinds.${g.kind}`) }}</dt>
      <dd class="min-w-0">
        <ul>
          <li v-for="item in g.items" :key="item.name" class="break-all">
            <span :class="g.kind === 'binds' || g.kind === 'images' ? 'font-mono' : ''">{{ item.name }}</span>
            <span v-if="item.note" class="ml-1 text-muted-foreground">{{ item.note }}</span>
          </li>
        </ul>
      </dd>
    </div>
  </dl>
</template>
