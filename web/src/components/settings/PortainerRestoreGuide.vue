<script setup lang="ts">
import { Download, Eye, EyeOff } from "@lucide/vue";
import { computed, onBeforeUnmount, reactive, ref, watch } from "vue";
import { useI18n } from "vue-i18n";
import { portainerApi } from "@/api/endpoints";
import type { PortainerBackupCopy, PortainerInstance } from "@/api/types";
import CommandBlock from "@/components/CommandBlock.vue";
import CopyButton from "@/components/CopyButton.vue";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import UiDialog from "@/components/ui/UiDialog.vue";
import { useLocale } from "@/i18n";
import { saveBlob } from "@/lib/download";
import { formatDateTime } from "@/lib/format";
import { backupFileName, SETUP_TOKEN_COMMAND, SETUP_TOKEN_LINE } from "@/lib/portainerBackups";

/**
 * How to load a copy into a new Portainer: Ferryway gives the file and its password, with one
 * step-up code each, and the user does the rest. The password lives in this component only and is
 * dropped when the window closes; an answer that arrives after that is ignored.
 */
const open = defineModel<boolean>("open", { required: true });
const props = defineProps<{ instance: Pick<PortainerInstance, "id" | "name">; copy: PortainerBackupCopy; /** The instance is no longer in Ferryway. */ removed?: boolean }>();
const { t } = useI18n();
const { locale } = useLocale();

const time = computed(() => formatDateTime(props.copy.created_at, locale.value));
const moved = computed(() => props.copy.moved_since.join(", "));
const version = computed(() => props.copy.portainer_version ?? t("common.unknown"));

const movedConfirmed = ref(false);
const movedError = ref("");
const downloaded = ref("");
const password = ref("");
const stepUp = reactive({ open: false, summary: "", confirmLabel: "", action: async (_code: string): Promise<void> => {} });
let unmounted = false;

function clear() {
  password.value = "";
  downloaded.value = "";
  movedConfirmed.value = false;
  movedError.value = "";
  stepUp.open = false;
}
watch([open, () => props.copy.run_id], clear);
watch(movedConfirmed, () => (movedError.value = ""));
onBeforeUnmount(() => {
  unmounted = true;
  clear();
});

/** The answer is still wanted: neither the window nor the code dialog was closed meanwhile. */
const wanted = () => !unmounted && open.value && stepUp.open;

function ask(summary: string, confirmLabel: string, action: (code: string) => Promise<void>) {
  if (moved.value && !movedConfirmed.value) {
    movedError.value = t("portainer.backup.guide.confirmFirst");
    return;
  }
  Object.assign(stepUp, { open: true, summary, confirmLabel, action });
}

function askDownload() {
  const { instance, copy } = props;
  downloaded.value = "";
  ask(t("portainer.backup.guide.downloadSummary", { name: instance.name, time: time.value }), t("portainer.backup.guide.download"), async (code) => {
    const blob = await portainerApi.downloadBackup(instance.id, copy.run_id, code);
    if (!wanted()) return;
    const file = backupFileName(instance.name, copy);
    saveBlob(blob, file);
    downloaded.value = file;
  });
}

function togglePassword() {
  if (password.value) {
    password.value = "";
    return;
  }
  const { instance, copy } = props;
  ask(t("portainer.backup.guide.passwordSummary", { name: instance.name, time: time.value }), t("portainer.backup.guide.showPassword"), async (code) => {
    const answer = await portainerApi.backupPassword(instance.id, copy.run_id, code);
    if (wanted()) password.value = answer.password;
  });
}
</script>

<template>
  <UiDialog
    v-model:open="open"
    wide
    :title="t('portainer.backup.guide.title', { name: instance.name })"
    :description="t('portainer.backup.guide.intro', { time })"
  >
    <ol class="list-decimal space-y-5 pl-5 text-sm marker:font-semibold" data-testid="restore-guide">
      <li class="space-y-1 pl-1">
        <h3 class="font-semibold">{{ t("portainer.backup.guide.off") }}</h3>
        <p>{{ t("portainer.backup.guide.offText") }}</p>
      </li>

      <li class="space-y-3 pl-1">
        <div class="space-y-1">
          <h3 class="font-semibold">{{ t("portainer.backup.guide.get") }}</h3>
          <p>{{ t("portainer.backup.guide.getText") }}</p>
        </div>
        <div v-if="moved" class="space-y-2" data-testid="guide-moved">
          <UiAlert variant="warning">{{ t("portainer.backup.movedSince", { stacks: moved }) }}</UiAlert>
          <label class="flex items-start gap-2">
            <input
              v-model="movedConfirmed"
              type="checkbox"
              class="mt-0.5 size-4 shrink-0 accent-primary"
              :aria-invalid="movedError ? true : undefined"
              :aria-describedby="movedError ? 'guide-moved-error' : undefined"
              data-testid="guide-moved-confirm"
            />
            <span class="min-w-0 break-words">{{ t("portainer.backup.guide.confirmMoved", { stacks: moved }) }}</span>
          </label>
          <p v-if="movedError" id="guide-moved-error" role="alert" class="text-danger" data-testid="guide-moved-error">{{ movedError }}</p>
        </div>

        <div class="space-y-1.5">
          <UiButton variant="secondary" size="sm" data-testid="guide-download" @click="askDownload">
            <Download class="size-4" aria-hidden="true" />
            {{ t("portainer.backup.guide.download") }}
          </UiButton>
          <p v-if="downloaded" role="status" class="[overflow-wrap:anywhere]" data-testid="guide-downloaded">
            {{ t("portainer.backup.guide.downloaded", { file: downloaded }) }}
          </p>
          <p class="text-xs text-muted-foreground">
            {{ t("portainer.backup.guide.sha256") }}
            <span class="block font-mono break-all" data-testid="guide-sha256">{{ copy.sha256 }}</span>
          </p>
        </div>

        <div class="space-y-1.5">
          <UiButton variant="secondary" size="sm" :aria-expanded="Boolean(password)" data-testid="guide-password" @click="togglePassword">
            <component :is="password ? EyeOff : Eye" class="size-4" aria-hidden="true" />
            {{ password ? t("portainer.backup.guide.hidePassword") : t("portainer.backup.guide.showPassword") }}
          </UiButton>
          <div v-if="password" class="space-y-2 rounded-lg border border-border bg-muted p-3">
            <p class="font-medium">{{ t("portainer.backup.guide.password") }}</p>
            <p class="font-mono break-all select-all" data-testid="guide-password-value">{{ password }}</p>
            <CopyButton :text="password" :label="t('portainer.backup.guide.copyPassword')" />
            <p class="text-xs text-muted-foreground">{{ t("portainer.backup.guide.passwordNote") }}</p>
          </div>
        </div>
      </li>

      <li class="space-y-1 pl-1">
        <h3 class="font-semibold">{{ t("portainer.backup.guide.start") }}</h3>
        <p>{{ t("portainer.backup.guide.startText", { version }) }}</p>
      </li>

      <li class="space-y-3 pl-1">
        <div class="space-y-1">
          <h3 class="font-semibold">{{ t("portainer.backup.guide.load") }}</h3>
          <p>{{ t("portainer.backup.guide.loadText") }}</p>
        </div>
        <CommandBlock :command="SETUP_TOKEN_COMMAND" :label="t('portainer.backup.guide.token', { line: SETUP_TOKEN_LINE })" />
      </li>

      <li class="space-y-1 pl-1">
        <h3 class="font-semibold">{{ t("portainer.backup.guide.signIn") }}</h3>
        <p>{{ t("portainer.backup.guide.signInText") }}</p>
      </li>

      <li class="space-y-1 pl-1">
        <h3 class="font-semibold">{{ removed ? t("portainer.backup.guide.add") : t("portainer.backup.guide.test") }}</h3>
        <p data-testid="guide-last">{{ removed ? t("portainer.backup.guide.addText") : t("portainer.backup.guide.testText") }}</p>
      </li>
    </ol>
    <div class="mt-5 flex justify-end">
      <UiButton variant="secondary" data-testid="guide-close" @click="open = false">{{ t("common.close") }}</UiButton>
    </div>
  </UiDialog>

  <!-- Opens over the steps, which stay as they are: closing it gives the focus back to its button. -->
  <StepUpDialog
    v-model:open="stepUp.open"
    :summary="stepUp.summary"
    :confirm-label="stepUp.confirmLabel"
    :action="stepUp.action"
    error-context="portainerBackup"
  />
</template>
