import type { SetupStatus } from "@/api/types";

/** Wizard pages, in order. Some have no server state of their own (code, recovery). */
export const WIZARD_STEPS = ["code", "admin", "totp", "recovery", "masterKey", "globals", "finish"] as const;
export type WizardStep = (typeof WIZARD_STEPS)[number];

export interface ResumePoint {
  step: WizardStep;
  /** The master key exists already: only the retype check is left. */
  masterKeyConfirm: boolean;
}

// Server step names from docs/dev/stage2-design.md (plus tolerated aliases),
// and the numbers of the wizard calls in that document (2 = create admin ... 7 = finish).
const BY_NAME: Record<string, ResumePoint> = {
  admin: { step: "admin", masterKeyConfirm: false },
  admin_totp: { step: "totp", masterKeyConfirm: false },
  totp: { step: "totp", masterKeyConfirm: false },
  master_key: { step: "masterKey", masterKeyConfirm: false },
  master_key_confirm: { step: "masterKey", masterKeyConfirm: true },
  confirm: { step: "masterKey", masterKeyConfirm: true },
  globals: { step: "globals", masterKeyConfirm: false },
  finish: { step: "finish", masterKeyConfirm: false },
};
const BY_NUMBER = ["admin", "admin_totp", "master_key", "master_key_confirm", "globals", "finish"];

export function resumePoint(status: SetupStatus | null): ResumePoint {
  const raw = status?.step;
  let name = typeof raw === "string" ? raw.toLowerCase().replace(/-/g, "_") : "";
  if (typeof raw === "number") name = BY_NUMBER[raw - 2] ?? "";
  return BY_NAME[name] ?? { step: "admin", masterKeyConfirm: false };
}

export function stepNumber(step: WizardStep): number {
  return WIZARD_STEPS.indexOf(step) + 1;
}
