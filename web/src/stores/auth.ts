import { defineStore } from "pinia";
import { computed, ref } from "vue";
import { authApi } from "@/api/endpoints";
import type { Language, User } from "@/api/types";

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
    const updated = await authApi.updateMe(language);
    if (user.value) user.value = updated && "id" in updated ? updated : { ...user.value, language };
  }

  return { user, checked, isAdmin, fetchMe, setUser, clear, logout, setLanguage };
});
