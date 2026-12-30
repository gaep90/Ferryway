import { mount } from "@vue/test-utils";
import { describe, expect, it } from "vitest";
import { defineComponent, ref } from "vue";
import UiInput from "@/components/ui/UiInput.vue";

const Form = defineComponent({
  components: { UiInput },
  setup() {
    const value = ref("");
    const error = ref("");
    // Like the forms of the app: the same text again when the value is still wrong.
    const submit = () => (error.value = value.value.startsWith("https://") ? "" : "Needs https");
    return { value, error, submit };
  },
  template: `<form @submit.prevent="submit"><UiInput v-model="value" label="Address" :error="error" /><button type="submit">Go</button></form>`,
});

describe("field errors", () => {
  it("go when the value changes and come back if the next check refuses it again", async () => {
    const w = mount(Form, { attachTo: document.body });
    await w.get("form").trigger("submit");
    expect(w.text()).toContain("Needs https");
    await w.get("input").setValue("http");
    expect(w.text()).not.toContain("Needs https");
    expect(w.get("input").attributes("aria-invalid")).toBeUndefined();
    await w.get("form").trigger("submit");
    expect(w.text()).toContain("Needs https");
    await w.get("input").setValue("https://portainer.example.test");
    await w.get("form").trigger("submit");
    expect(w.text()).not.toContain("Needs https");
    w.unmount();
  });
});
