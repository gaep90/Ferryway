import { mount } from "@vue/test-utils";
import { describe, expect, it } from "vitest";
import { createAppI18n } from "@/i18n";
import OverviewView from "@/views/OverviewView.vue";

describe("OverviewView", () => {
  it("renders in Italian", () => {
    const w = mount(OverviewView, { global: { plugins: [createAppI18n("it")] } });
    expect(w.text()).toContain("Panoramica");
  });
});
