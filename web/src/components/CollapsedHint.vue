<script setup lang="ts">
import { TooltipContent, TooltipPortal, TooltipRoot, TooltipTrigger } from "reka-ui";

// In the collapsed sidebar the controls show only an icon: this shows their name beside them on
// hover and on keyboard focus (a title attribute appears only on hover). The tree is the same
// whether enabled or not, so toggling never re-creates the control and focus stays on it.
// Needs a TooltipProvider above.
defineProps<{ label: string; enabled: boolean }>();
</script>

<template>
  <TooltipRoot :disabled="!enabled">
    <TooltipTrigger as-child>
      <slot />
    </TooltipTrigger>
    <TooltipPortal v-if="enabled">
      <TooltipContent
        side="right"
        :side-offset="8"
        class="z-50 rounded-md bg-code px-2 py-1 text-xs font-medium text-code-foreground shadow-md"
        data-testid="collapsed-hint"
      >
        {{ label }}
      </TooltipContent>
    </TooltipPortal>
  </TooltipRoot>
</template>
