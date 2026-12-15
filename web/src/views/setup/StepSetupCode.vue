<script setup lang="ts">
import { History, KeyRound } from "@lucide/vue";
import { ref } from "vue";
import { useI18n } from "vue-i18n";
import BrandIllustration from "@/components/BrandIllustration.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiInput from "@/components/ui/UiInput.vue";

defineProps<{ resumeLabel: string | null; rejected: boolean }>();
const emit = defineEmits<{ next: [code: string]; restore: [code: string] }>();
const { t } = useI18n();

const code = ref("");
const error = ref("");

function submit() {
  const value = code.value.trim().toUpperCase();
  if (!value) {
    error.value = t("errors.required");
    return;
  }
  error.value = "";
  emit("next", value);
  code.value = "";
}

/** "Restore an existing installation" needs the setup code too: every wizard call checks it. */
function restore() {
  const value = code.value.trim().toUpperCase();
  if (!value) {
    error.value = t("recovery.codeFirst");
    return;
  }
  error.value = "";
  emit("restore", value);
  code.value = "";
}
</script>

<template>
  <div class="space-y-5">
    <!-- Not on phones: the code field stays in view. -->
    <BrandIllustration name="setup-welcome" class="mx-auto hidden w-72 sm:block" />
    <p class="text-sm text-foreground-soft">{{ t("setup.code.intro") }}</p>
    <UiAlert v-if="rejected" variant="error" :title="t('setup.code.rejectedTitle')">
      {{ t("errors.setupCodeRejected") }}
    </UiAlert>
    <UiAlert v-if="resumeLabel" variant="info">{{ t("setup.code.resume", { step: resumeLabel }) }}</UiAlert>
    <form class="space-y-4" novalidate @submit.prevent="submit">
      <UiInput
        v-model="code"
        :label="t('setup.code.label')"
        :hint="t('setup.code.hint')"
        :error="error"
        mono
        autocomplete="off"
        autocapitalize="characters"
        spellcheck="false"
        placeholder="XXXX-XXXX-…"
        data-testid="setup-code"
      />
      <UiButton type="submit">
        <KeyRound class="size-4" aria-hidden="true" />
        {{ t("common.continue") }}
      </UiButton>
    </form>
    <div class="border-t border-border pt-4">
      <UiButton variant="secondary" aria-describedby="restore-hint" data-testid="restore-start" @click="restore">
        <History class="size-4" aria-hidden="true" />
        {{ t("setup.code.restore") }}
      </UiButton>
      <p id="restore-hint" class="mt-2 text-xs text-muted-foreground">{{ t("recovery.entryHint") }}</p>
    </div>
  </div>
</template>
