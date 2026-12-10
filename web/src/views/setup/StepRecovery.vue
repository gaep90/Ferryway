<script setup lang="ts">
import { useI18n } from "vue-i18n";
import RecoveryCodesPanel from "@/components/RecoveryCodesPanel.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";

defineProps<{ codes: string[] }>();
const emit = defineEmits<{ next: [] }>();
const { t } = useI18n();
</script>

<template>
  <div class="space-y-4">
    <RecoveryCodesPanel v-if="codes.length" :codes="codes" @done="emit('next')" />
    <template v-else>
      <UiAlert variant="info">{{ t("setup.recovery.missing") }}</UiAlert>
      <UiButton @click="emit('next')">{{ t("common.continue") }}</UiButton>
    </template>
  </div>
</template>
