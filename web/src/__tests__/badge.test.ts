import { mount } from "@vue/test-utils";
import { describe, expect, it } from "vitest";

import UiBadge from "@/components/ui/UiBadge.vue";
import { stateLook } from "@/lib/activity";
import { runLook } from "@/lib/schedules";

const icon = (look: { icon: unknown }) => mount(UiBadge, { props: { icon: look.icon as never } }).find("svg");

describe("UiBadge", () => {
  it("turns the icon while something is running, unless the system asks for less motion", () => {
    for (const look of [stateLook("running"), runLook("running")]) {
      expect(icon(look).classes()).toEqual(expect.arrayContaining(["animate-spin", "motion-reduce:animate-none"]));
    }
  });

  it("keeps every other icon still", () => {
    for (const state of ["waiting", "sent", "succeeded", "failed", "unknown", "skipped", "pending"]) {
      expect(icon(stateLook(state)).classes()).not.toContain("animate-spin");
    }
  });
});
