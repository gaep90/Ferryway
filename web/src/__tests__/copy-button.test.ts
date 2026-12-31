import { mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import CopyButton from "@/components/CopyButton.vue";
import { createAppI18n } from "@/i18n";

/** Over plain HTTP browsers give a page no navigator.clipboard. */
function withoutClipboard(copies: boolean) {
  vi.stubGlobal("navigator", { ...navigator, clipboard: undefined });
  const seen: string[] = [];
  document.execCommand = vi.fn(() => {
    const field = document.activeElement as HTMLTextAreaElement;
    seen.push(field.value.slice(field.selectionStart, field.selectionEnd));
    return copies;
  });
  return seen;
}

describe("copy button without the clipboard API", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("copies through a selected field and leaves nothing on the page", async () => {
    const seen = withoutClipboard(true);
    const w = mount(CopyButton, { props: { text: "AAAA-BBBB" }, global: { plugins: [createAppI18n("en")] }, attachTo: document.body });
    w.get("button").element.focus();
    await w.get("button").trigger("click");
    await vi.waitFor(() => expect(seen).toEqual(["AAAA-BBBB"]));
    expect(w.find('[role="alert"]').exists()).toBe(false);
    expect(document.querySelector("textarea")).toBeNull();
    expect(document.activeElement).toBe(w.get("button").element);
    w.unmount();
  });

  it("says so when the browser refuses", async () => {
    withoutClipboard(false);
    const w = mount(CopyButton, { props: { text: "AAAA-BBBB" }, global: { plugins: [createAppI18n("en")] }, attachTo: document.body });
    await w.get("button").trigger("click");
    await vi.waitFor(() => expect(w.find('[role="alert"]').exists()).toBe(true));
    w.unmount();
  });
});
