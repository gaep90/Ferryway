<script setup lang="ts">
import { Link2 } from "@lucide/vue";
import { computed, onMounted, ref } from "vue";
import { useI18n } from "vue-i18n";
import { useRoute } from "vue-router";
import { oidcApi } from "@/api/endpoints";
import StepUpDialog from "@/components/StepUpDialog.vue";
import UiAlert from "@/components/ui/UiAlert.vue";
import UiButton from "@/components/ui/UiButton.vue";
import { browser } from "@/lib/oidc";
import { useAuthStore } from "@/stores/auth";

/** Settings → External account (phase 3), every role; absent while the OIDC sign-in is off. */
const { t } = useI18n();
const auth = useAuthStore();
const route = useRoute();

const provider = ref<string | null>(null);
const asking = ref(false);
/** Without a password the link is the only way in, and stays. */
const only = computed(() => auth.user?.has_password === false);
const message = ref(route.query.linked ? t("settings.external.linkedNow") : "");

onMounted(async () => {
  try {
    provider.value = await oidcApi.provider();
  } catch {
    // Nothing to link without an answer.
  }
});

let target = "";
async function act(code: string) {
  target = "";
  if (auth.user?.oidc_linked) {
    await oidcApi.unlink(code);
    await auth.fetchMe();
    message.value = t("settings.external.unlinked");
  } else {
    target = await oidcApi.link(code);
  }
}

function done() {
  if (target) browser.go(target);
}
</script>

<template>
  <section
    v-if="provider"
    class="space-y-4 rounded-xl border border-border bg-card p-5"
    aria-labelledby="external-title"
    data-testid="oidc-link"
  >
    <div>
      <h2 id="external-title" class="flex items-center gap-2 text-lg font-semibold">
        <Link2 class="size-5 text-muted-foreground" aria-hidden="true" />
        {{ t("settings.external.title", { name: provider }) }}
      </h2>
      <p class="mt-1 text-sm text-muted-foreground">
        {{ t(only ? "settings.external.only" : auth.user?.oidc_linked ? "settings.external.linked" : "settings.external.intro", { name: provider }) }}
      </p>
    </div>
    <UiAlert v-if="message" variant="success">{{ message }}</UiAlert>
    <UiButton v-if="!only" variant="secondary" data-testid="oidc-link-action" @click="asking = true">{{
      t(auth.user?.oidc_linked ? "settings.external.unlink" : "settings.external.link")
    }}</UiButton>
    <StepUpDialog
      v-model:open="asking"
      :summary="t(auth.user?.oidc_linked ? 'settings.external.unlinkSummary' : 'settings.external.linkSummary', { name: provider })"
      :action="act"
      :confirm-label="t(auth.user?.oidc_linked ? 'settings.external.unlink' : 'settings.external.link')"
      @done="done"
    />
  </section>
</template>
