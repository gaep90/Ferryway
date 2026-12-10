import { ref } from "vue";
import { useI18n } from "vue-i18n";
import { ApiError } from "@/api/client";
import { codeKey, errorKey } from "@/lib/errors";

/**
 * Error handling shared by the wizard steps. A refused setup code sends the user back
 * to the first step (the code is checked by every wizard call, not by a call of its own).
 */
export function useSetupError(onCodeRejected: () => void) {
  const { t } = useI18n();
  const error = ref("");

  function handle(err: unknown, overrides: Partial<Record<number, string>> = {}) {
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
      onCodeRejected();
      return;
    }
    // A machine code from the central is the most precise; then the step's own reading of
    // the status; then the generic one.
    const override = err instanceof ApiError ? overrides[err.status] : undefined;
    error.value = t(codeKey(err) ?? override ?? errorKey(err, "setup"));
  }

  return { error, handle };
}
