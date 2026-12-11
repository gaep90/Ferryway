<script setup lang="ts">
/** An on/off switch with a visible state text (state is never shown by colour alone). */
withDefaults(
  defineProps<{ checked: boolean; label: string; onText: string; offText: string; disabled?: boolean; busy?: boolean }>(),
  { disabled: false, busy: false },
);
const emit = defineEmits<{ change: [value: boolean] }>();
</script>

<template>
  <button
    type="button"
    role="switch"
    :aria-checked="checked"
    :aria-label="label"
    :aria-busy="busy || undefined"
    :disabled="disabled || busy"
    class="group inline-flex items-center gap-2 rounded-full text-sm disabled:cursor-not-allowed disabled:opacity-55"
    @click="emit('change', !checked)"
  >
    <span
      :class="[
        'relative inline-flex h-5 w-9 shrink-0 items-center rounded-full border transition-colors',
        checked
          ? 'border-teal-700 bg-teal-700 dark:border-teal-500 dark:bg-teal-500'
          : 'border-zinc-400 bg-zinc-200 dark:border-zinc-600 dark:bg-zinc-700',
      ]"
      aria-hidden="true"
    >
      <span
        :class="[
          'inline-block size-3.5 rounded-full bg-white shadow transition-transform',
          checked ? 'translate-x-[1.125rem]' : 'translate-x-0.5',
        ]"
      />
    </span>
    <span class="font-medium" aria-hidden="true">{{ checked ? onText : offText }}</span>
  </button>
</template>
