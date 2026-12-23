import { defineStore } from "pinia";
import { computed, ref } from "vue";
import { authApi } from "@/api/endpoints";
import type { Language, OverviewPrefs, User } from "@/api/types";
import { initialPrefs } from "@/lib/overview";

/** Signed-in user. Holds identity only: no password, code or token is ever kept here. */
export const useAuthStore = defineStore("auth", () => {
  const user = ref<User | null>(null);
  /** True once the session was checked with the central at least once. */
  const checked = ref(false);
  const isAdmin = computed(() => user.value?.role === "admin");

  async function fetchMe(): Promise<User | null> {
    try {
      user.value = await authApi.me();
    } catch {
      // 401 (no session) and network errors both lead to the sign-in page, which reports problems.
      user.value = null;
    }
    checked.value = true;
    return user.value;
  }

  function setUser(next: User) {
    user.value = next;
    checked.value = true;
  }

  function clear() {
    user.value = null;
    checked.value = true;
  }

  async function logout() {
    try {
      await authApi.logout();
    } catch {
      // The local state is cleared anyway; the server session expires on its own.
    }
    clear();
  }

  async function setLanguage(language: Language) {
    const updated = await authApi.updateMe({ language });
    if (user.value) user.value = updated && "id" in updated ? updated : { ...user.value, language };
  }

  /** The user's choices for the Overview; the initial values until the account is known. */
  const overview = computed<OverviewPrefs>(() => user.value?.overview ?? initialPrefs());

  // One save at a time, the newest choice last: two quick changes never arrive swapped.
  let saving: Promise<void> = Promise.resolve();
  let newest = 0;

  /** Shown at once and saved on the account; a refused save puts the saved choice back and throws. */
  async function setOverview(next: OverviewPrefs) {
    if (!user.value) return;
    const mine = ++newest;
    const id = user.value.id;
    user.value = { ...user.value, overview: next };
    const turn = saving.then(async () => {
      // Overtaken while waiting: the newer choice holds this one too.
      if (mine === newest) await authApi.updateMe({ overview: next });
    });
    saving = turn.catch(() => undefined);
    try {
      await turn;
    } catch (err) {
      if (mine === newest && user.value?.id === id) {
        const saved = await authApi.me().catch(() => null);
        if (mine === newest && saved) user.value = saved;
      }
      throw err;
    }
  }

  return { user, checked, isAdmin, overview, fetchMe, setUser, clear, logout, setLanguage, setOverview };
});
