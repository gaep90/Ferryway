<script setup lang="ts">
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import { groupKey, secretFromOtpauth } from "@/lib/otp";
import CopyButton from "./CopyButton.vue";
import QrCode from "./QrCode.vue";

const props = withDefaults(defineProps<{ otpauth: string; secret?: string }>(), { secret: "" });
const { t } = useI18n();
const plainSecret = computed(() => props.secret || secretFromOtpauth(props.otpauth) || "");
</script>

<template>
  <div class="flex flex-col gap-5 sm:flex-row sm:items-start">
    <div class="shrink-0">
      <QrCode :value="otpauth" :alt="t('enrol.qrAlt')" />
    </div>
    <div class="space-y-3 text-sm">
      <p>{{ t("enrol.scan") }}</p>
      <div v-if="plainSecret" class="space-y-2">
        <p class="font-medium">{{ t("enrol.manual") }}</p>
        <p class="font-mono text-base tracking-wider break-all" data-testid="totp-secret">
          {{ groupKey(plainSecret).join(" ") }}
        </p>
        <CopyButton :text="plainSecret" :label="t('enrol.copySecret')" />
        <p class="text-xs text-zinc-600 dark:text-zinc-400">{{ t("enrol.manualHint") }}</p>
      </div>
    </div>
  </div>
</template>
