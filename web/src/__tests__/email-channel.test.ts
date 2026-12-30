import { flushPromises } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AlertChannel } from "@/api/alerts";
import ChannelDialog from "@/components/alerts/ChannelDialog.vue";
import { mockApi, mountApp } from "./helpers";

const CHANNEL: AlertChannel = {
  id: "0190a0b2-0000-7000-8000-00000000000a",
  name: "mail-example",
  kind: "email",
  enabled: true,
  language: "en",
  min_severity: "medium",
  events: null,
  summary: {
    host: "mail.example.test",
    port: 587,
    security: "starttls",
    username: "backup@example.test",
    password_set: true,
    sender: "ferryway@example.test",
    recipients: ["admin@example.test", "second@example.test"],
  },
  last_sent_at: null,
  last_error: null,
  last_error_at: null,
  failed_deliveries: 0,
  created_at: "2026-12-10T03:00:00Z",
  updated_at: "2026-12-10T03:00:00Z",
};
const id = (name: string) => `[data-testid="${name}"]`;

afterEach(() => vi.unstubAllGlobals());

async function dialog(channel: AlertChannel | null) {
  const api = mockApi({
    "POST /alerts/channels": { status: 201, body: CHANNEL },
    [`PATCH /alerts/channels/${CHANNEL.id}`]: { body: CHANNEL },
  });
  const { wrapper } = await mountApp(ChannelDialog, { props: { open: false, channel, events: [] } });
  await wrapper.setProps({ open: true });
  await flushPromises();
  return { api, wrapper };
}

describe("email channel", () => {
  it("creates one, with the usual port of the chosen connection", async () => {
    const { api, wrapper } = await dialog(null);
    await wrapper.get(id("channel-kind")).setValue("email");
    await wrapper.get(id("channel-name")).setValue("mail-example");
    await wrapper.get(id("mail-host")).setValue("mail.example.test");
    await wrapper.get(id("mail-security")).setValue("tls");
    await wrapper.get(id("mail-user")).setValue("backup@example.test");
    await wrapper.get(id("mail-password")).setValue("test-only-password");
    await wrapper.get(id("mail-sender")).setValue("ferryway@example.test");
    await wrapper.get(id("mail-recipients")).setValue("admin@example.test\nsecond@example.test, third@example.test");
    await wrapper.get("form").trigger("submit");
    await flushPromises();
    const body = api.calls.find((x) => x.method === "POST")?.body as Record<string, unknown>;
    expect(body.kind).toBe("email");
    expect(body.email).toEqual({
      host: "mail.example.test",
      port: 465,
      security: "tls",
      username: "backup@example.test",
      password: "test-only-password",
      sender: "ferryway@example.test",
      recipients: ["admin@example.test", "second@example.test", "third@example.test"],
    });
  });

  it("keeps the saved password when none is typed, and a port of one's own", async () => {
    const { api, wrapper } = await dialog({ ...CHANNEL, summary: { ...CHANNEL.summary, port: 2525 } });
    expect(wrapper.get(id("mail-password")).element).toHaveProperty("value", "");
    await wrapper.get(id("mail-security")).setValue("tls");
    await wrapper.get("form").trigger("submit");
    await flushPromises();
    const { email } = api.calls.find((x) => x.method === "PATCH")?.body as { email: Record<string, unknown> };
    expect(email).not.toHaveProperty("password");
    expect(email.port).toBe(2525);
  });

  it("sends no user name on an unencrypted connection", async () => {
    const { api, wrapper } = await dialog(CHANNEL);
    await wrapper.get(id("mail-security")).setValue("none");
    expect(wrapper.find(id("mail-password")).exists()).toBe(false);
    await wrapper.get("form").trigger("submit");
    await flushPromises();
    const { email } = api.calls.find((x) => x.method === "PATCH")?.body as { email: Record<string, unknown> };
    expect(email).toMatchObject({ username: null, port: 25, security: "none" });
  });
});
