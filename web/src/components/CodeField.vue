<script setup lang="ts">
import UiInput from "./ui/UiInput.vue";

const model = defineModel<string>({ required: true });
withDefaults(defineProps<{ label: string; error?: string; hint?: string; recovery?: boolean }>(), {
  error: "",
  hint: "",
  recovery: false,
});
</script>

<template>
  <UiInput
    v-if="!recovery"
    v-model="model"
    :label="label"
    :error="error"
    :hint="hint"
    mono
    inputmode="numeric"
    autocomplete="one-time-code"
    maxlength="7"
    pattern="[0-9]*"
    spellcheck="false"
    data-testid="totp-input"
  />
  <UiInput
    v-else
    v-model="model"
    :label="label"
    :error="error"
    :hint="hint"
    mono
    autocomplete="off"
    autocapitalize="characters"
    spellcheck="false"
    maxlength="64"
    data-testid="recovery-input"
  />
</template>
