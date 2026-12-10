<script setup lang="ts">
import { Eye, ShieldCheck } from "@lucide/vue";
import { useI18n } from "vue-i18n";
import type { Role } from "@/api/types";
import UiBadge from "./ui/UiBadge.vue";

defineProps<{ role: Role }>();
const { t } = useI18n();
</script>

<template>
  <UiBadge v-if="role === 'admin'" tone="info" :icon="ShieldCheck">{{ t("roles.admin") }}</UiBadge>
  <UiBadge v-else tone="neutral" :icon="Eye">{{ t("roles.observer") }}</UiBadge>
</template>
