<script setup lang="ts">
import { X } from "@lucide/vue";
import { DialogClose, DialogContent, DialogDescription, DialogOverlay, DialogPortal, DialogRoot, DialogTitle } from "reka-ui";
import { useI18n } from "vue-i18n";

const open = defineModel<boolean>("open", { required: true });
withDefaults(defineProps<{ title: string; description: string; wide?: boolean }>(), { wide: false });
const { t } = useI18n();
</script>

<template>
  <DialogRoot v-model:open="open">
    <DialogPortal>
      <!-- Same level as the content: a dialog opened over another one also dims that one. -->
      <DialogOverlay class="fixed inset-0 z-50 bg-overlay" />
      <DialogContent
        class="fixed top-1/2 left-1/2 z-50 max-h-[calc(100vh-2rem)] -translate-x-1/2 -translate-y-1/2 overflow-y-auto rounded-xl border border-border bg-card p-6 text-foreground shadow-2xl"
        :class="wide ? 'w-[min(44rem,calc(100vw-2rem))]' : 'w-[min(32rem,calc(100vw-2rem))]'"
      >
        <DialogTitle class="pr-8 text-lg font-semibold">{{ title }}</DialogTitle>
        <DialogDescription class="mt-1 text-sm text-muted-foreground">{{ description }}</DialogDescription>
        <div class="mt-4">
          <slot />
        </div>
        <DialogClose
          class="absolute top-3 right-3 rounded-md p-1 text-muted-foreground hover:bg-accent"
          :aria-label="t('common.close')"
        >
          <X class="size-5" aria-hidden="true" />
        </DialogClose>
      </DialogContent>
    </DialogPortal>
  </DialogRoot>
</template>
