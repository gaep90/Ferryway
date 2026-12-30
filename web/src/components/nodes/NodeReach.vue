<script setup lang="ts">
import { reactive, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { nodesApi } from "@/api/endpoints";
import type { PublicAddressCheck } from "@/api/types";
import { errorKey } from "@/lib/errors";
import UiAlert from "../ui/UiAlert.vue";
import UiButton from "../ui/UiButton.vue";
import UiInput from "../ui/UiInput.vue";

/**
 * Where a new node sits: in the network of the central, or outside it, where its agent needs the
 * public address. That one is asked here the first time, and checked before anything is installed.
 */
const remote = defineModel<boolean>({ required: true });
/** The chosen address is there. */
const ready = defineModel<boolean>("ready", { required: true });
const { t } = useI18n();

const saved = ref<{ host: string; port: number } | null>(null);
const form = reactive({ host: "", port: "443" });
const editing = ref(false);
const busy = ref(false);
const error = ref("");
const check = ref<PublicAddressCheck | null>(null);

watch(
  remote,
  async (on) => {
    ready.value = !on || saved.value !== null;
    if (!on || saved.value) return;
    try {
      const s = await nodesApi.settings();
      if (s.public_host) {
        Object.assign(form, { host: s.public_host, port: String(s.public_port) });
        await save();
      } else editing.value = true;
    } catch (err) {
      error.value = t(errorKey(err));
    }
  },
  { immediate: true },
);

/** Saves the address, or only checks one already saved. */
async function save() {
  busy.value = true;
  error.value = "";
  check.value = null;
  try {
    const answer = await nodesApi.publicAddress(form.host.trim(), Number(form.port));
    saved.value = { host: answer.host, port: answer.port };
    check.value = answer.check;
    editing.value = false;
    ready.value = true;
  } catch (err) {
    error.value = t(errorKey(err));
  } finally {
    busy.value = false;
  }
}
const radio = "mt-0.5 size-4 accent-primary";
</script>

<template>
  <fieldset class="space-y-2">
    <legend class="text-sm font-medium">{{ t("nodes.reach.title") }}</legend>
    <label class="flex items-start gap-2 text-sm">
      <input type="radio" name="reach" :class="radio" :checked="!remote" data-testid="reach-near" @change="remote = false" />
      <span class="font-medium">{{ t("nodes.reach.near") }}</span>
    </label>
    <label class="flex items-start gap-2 text-sm">
      <input type="radio" name="reach" :class="radio" :checked="remote" data-testid="reach-far" @change="remote = true" />
      <span>
        <span class="font-medium">{{ t("nodes.reach.far") }}</span>
        <span class="block text-muted-foreground">{{ t("nodes.reach.farHint") }}</span>
      </span>
    </label>
    <div v-if="remote" class="space-y-3 rounded-lg border border-border p-3" data-testid="reach-address">
      <template v-if="editing">
        <div class="grid gap-3 sm:grid-cols-[1fr_7rem]">
          <UiInput v-model="form.host" :label="t('nodes.reach.host')" autocomplete="off" spellcheck="false" data-testid="reach-host" />
          <UiInput v-model="form.port" type="number" min="1" max="65535" :label="t('nodes.reach.port')" data-testid="reach-port" />
        </div>
        <p class="text-sm text-muted-foreground">{{ t("nodes.reach.hint") }}</p>
        <UiButton size="sm" variant="secondary" :loading="busy" :disabled="!form.host.trim() || !form.port" data-testid="reach-save" @click="save">
          {{ t("nodes.reach.save") }}
        </UiButton>
      </template>
      <template v-else-if="saved">
        <p class="font-mono text-sm break-all">{{ saved.host }}:{{ saved.port }}</p>
        <UiAlert v-if="check" :variant="check === 'ok' ? 'success' : check === 'other_certificate' ? 'error' : 'warning'" data-testid="reach-check">
          {{ t(`nodes.reach.checks.${check}`) }}
        </UiAlert>
        <div class="flex flex-wrap gap-2">
          <UiButton size="sm" variant="secondary" :loading="busy" data-testid="reach-again" @click="save">{{ t("nodes.reach.again") }}</UiButton>
          <UiButton size="sm" variant="ghost" data-testid="reach-edit" @click="editing = true">{{ t("nodes.reach.edit") }}</UiButton>
        </div>
      </template>
      <p v-else-if="!error" role="status" class="text-sm text-muted-foreground">{{ t("common.loading") }}</p>
      <UiAlert v-if="error" variant="error" data-testid="reach-error">{{ error }}</UiAlert>
    </div>
  </fieldset>
</template>
