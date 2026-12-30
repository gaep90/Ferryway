import { flushPromises, type VueWrapper } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useAuthStore } from "@/stores/auth";
import PortainerView from "@/views/PortainerView.vue";
import { ADMIN, mockApi, mountApp, OBSERVER, STEP_UP_REFUSED } from "./helpers";
import { ENVIRONMENTS, INSTANCE } from "./stack-fixtures";

afterEach(() => vi.unstubAllGlobals());

// Invented values only.
const KEY = "ptr_fake-api-key-0000";
const CERT = {
  sha256: "12:34:56:78:9A:BC:DE:F0:12:34:56:78:9A:BC:DE:F0:12:34:56:78:9A:BC:DE:F0:12:34:56:78:9A:BC:DE:F0",
  subject: "O=Portainer",
  san: ["localhost", "0.0.0.0"],
  not_after: "2031-12-01T00:00:00Z",
  pem: "-----BEGIN CERTIFICATE-----\nMIIBfake\n-----END CERTIFICATE-----",
};
const IPATH = `/portainer-instances/${INSTANCE.id}`;

async function mountAs(user: typeof ADMIN | typeof OBSERVER, locale: "en" | "it" = "en") {
  const ctx = await mountApp(PortainerView, { path: "/portainer", locale });
  useAuthStore().setUser(user);
  await flushPromises();
  return ctx;
}

async function submitForm(w: VueWrapper, testid: string) {
  w.get(`[data-testid="${testid}"]`).element.closest("form")!.dispatchEvent(new Event("submit"));
  await flushPromises();
}

async function confirmStepUp(w: VueWrapper, code: string) {
  await w.get('[data-testid="totp-input"]').setValue(code);
  await submitForm(w, "stepup-submit");
}

describe("settings: Portainer instances", () => {
  it("lists instances without any key; observers cannot change them or see environments", async () => {
    const api = mockApi({ "GET /portainer-instances": { body: [INSTANCE] } });
    const { wrapper: w } = await mountAs(OBSERVER);
    const row = w.get('[data-testid="portainer-portainer-example"]');
    expect(row.text()).toContain("https://portainer.example.test:9443");
    expect(row.get('[data-testid="tls-mode"]').text()).toContain("Trusted certificate AA:BB:CC:DD:EE:FF:00:11…");
    expect(row.text()).toContain("2.45.5");
    expect(w.find('[data-testid="portainer-add"]').exists()).toBe(false);
    expect(w.find('[data-testid="portainer-edit-portainer-example"]').exists()).toBe(false);
    expect(w.find('[data-testid="portainer-envs-portainer-example"]').exists()).toBe(false);
    expect(api.calls.some((c) => c.path.endsWith("/environments"))).toBe(false);
    w.unmount();
  });

  it("adds an instance with a trusted certificate, without a code, and forgets the key", async () => {
    const created = { ...INSTANCE, id: "0190a0b2-0000-7000-8000-0000000000e2", name: "portainer-new" };
    const api = mockApi({
      "GET /portainer-instances": [{ body: [] }, { body: [created] }],
      "POST /portainer-instances/certificate": { body: CERT },
      "POST /portainer-instances": [STEP_UP_REFUSED, { status: 201, body: created }],
    });
    const { wrapper: w } = await mountAs(ADMIN);
    expect(w.get('[data-testid="portainer-empty"]').text()).toContain("No Portainer instance");

    await w.get('[data-testid="portainer-add"]').trigger("click");
    await submitForm(w, "portainer-submit");
    expect(w.text()).toContain("This field is required.");
    expect(w.text()).toContain("Enter the API key of a Portainer administrator.");

    await w.get('[data-testid="portainer-name"]').setValue("portainer-new");
    await w.get('[data-testid="portainer-url"]').setValue("https://portainer.example.test:9443");
    await w.get('[data-testid="portainer-key"]').setValue(KEY);
    await w.get('[data-testid="tls-pinned"]').setValue(true);
    await submitForm(w, "portainer-submit");
    expect(w.text()).toContain("Fetch the certificate and confirm that you trust it");

    await w.get('[data-testid="cert-fetch"]').trigger("click");
    await flushPromises();
    const certCall = api.find("POST", "/portainer-instances/certificate")[0]!;
    // The certificate request carries the address only, never the key.
    expect(certCall.body).toEqual({ url: "https://portainer.example.test:9443" });
    expect(w.get('[data-testid="cert-fingerprint"]').text()).toBe(CERT.sha256);
    expect(w.get('[data-testid="cert-details"]').text()).toContain("localhost, 0.0.0.0");
    await w.get('[data-testid="cert-trust"]').setValue(true);
    await submitForm(w, "portainer-submit");

    expect(w.get('[data-testid="stepup-summary"]').text()).toContain("portainer-new");
    // A refused request can be tried again.
    expect(w.find('[data-testid="totp-input"]').exists()).toBe(false);
    await submitForm(w, "stepup-submit");

    const posts = api.find("POST", "/portainer-instances");
    expect(posts).toHaveLength(2);
    expect(posts[1]!.headers["x-ferryway-totp"]).toBeUndefined();
    expect(posts[1]!.body).toEqual({
      name: "portainer-new",
      url: "https://portainer.example.test:9443",
      allow_http: false,
      api_key: KEY,
      pinned_cert_pem: CERT.pem,
      ca_pem: null,
    });
    expect(w.get('[data-testid="portainer-success"]').text()).toBe("portainer-new added.");
    expect(w.find('[data-testid="portainer-portainer-new"]').exists()).toBe(true);
    expect(w.html()).not.toContain(KEY);

    // Reopening the form starts empty: the key is gone.
    await w.get('[data-testid="portainer-add"]').trigger("click");
    expect((w.get('[data-testid="portainer-key"]').element as HTMLInputElement).value).toBe("");
    w.unmount();
  });

  it("returns to the form with what was typed when the save fails", async () => {
    mockApi({
      "GET /portainer-instances": { body: [] },
      "POST /portainer-instances": { status: 502, body: { detail: "upstream" } },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="portainer-add"]').trigger("click");
    await w.get('[data-testid="portainer-name"]').setValue("portainer-new");
    await w.get('[data-testid="portainer-url"]').setValue("https://portainer.example.test");
    await w.get('[data-testid="portainer-key"]').setValue(KEY);
    await submitForm(w, "portainer-submit");
    expect(w.text()).toContain("Portainer did not answer");
    w.findAll("button").find((b) => b.text() === "Cancel")!.trigger("click");
    await flushPromises();
    expect((w.get('[data-testid="portainer-name"]').element as HTMLInputElement).value).toBe("portainer-new");
    w.unmount();
  });

  it("asks for an explicit opt-in before plain HTTP", async () => {
    const api = mockApi({ "GET /portainer-instances": { body: [] }, "POST /portainer-instances": { status: 201, body: INSTANCE } });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="portainer-add"]').trigger("click");
    await w.get('[data-testid="portainer-name"]').setValue("portainer-lab");
    await w.get('[data-testid="portainer-url"]').setValue("http://192.0.2.10:9000");
    await w.get('[data-testid="portainer-key"]').setValue(KEY);
    expect(w.find('[data-testid="tls-pinned"]').exists()).toBe(false);
    expect(w.get('[data-testid="portainer-http"]').text()).toContain("travels unencrypted");
    await submitForm(w, "portainer-submit");
    expect(w.text()).toContain("This address uses plain HTTP");
    await w.get('[data-testid="portainer-allow-http"]').setValue(true);
    await submitForm(w, "portainer-submit");
    expect(api.find("POST", "/portainer-instances")[0]!.body).toMatchObject({ url: "http://192.0.2.10:9000", allow_http: true });
    w.unmount();
  });

  it("completes an address typed without https:// and shows a certificate nobody vouches for", async () => {
    const api = mockApi({
      "GET /portainer-instances": { body: [] },
      "POST /portainer-instances/address": { body: { url: "https://192.0.2.10:9443", certificate: CERT } },
      "POST /portainer-instances": { status: 201, body: INSTANCE },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="portainer-add"]').trigger("click");
    await w.get('[data-testid="portainer-name"]').setValue("portainer-lab");
    await w.get('[data-testid="portainer-url"]').setValue("192.0.2.10:9443");
    await w.get('[data-testid="portainer-key"]').setValue(KEY);
    await submitForm(w, "portainer-submit");
    expect(api.find("POST", "/portainer-instances/address")[0]!.body).toEqual({ address: "192.0.2.10:9443" }); // never the key
    expect(api.find("POST", "/portainer-instances")).toHaveLength(0);
    expect((w.get('[data-testid="portainer-url"]').element as HTMLInputElement).value).toBe("https://192.0.2.10:9443");
    expect(w.get('[data-testid="cert-fingerprint"]').text()).toBe(CERT.sha256);
    await w.get('[data-testid="cert-trust"]').setValue(true);
    await submitForm(w, "portainer-submit");
    expect(api.find("POST", "/portainer-instances")[0]!.body).toMatchObject({ url: "https://192.0.2.10:9443", pinned_cert_pem: CERT.pem });
    w.unmount();
  });

  it("asks before using HTTP when only HTTP answers, and says when nothing does", async () => {
    const api = mockApi({
      "GET /portainer-instances": { body: [] },
      "POST /portainer-instances/address": [
        { status: 502, body: { detail: "no", code: "unreachable" } },
        { body: { url: "http://192.0.2.10:9000", certificate: null } },
      ],
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="portainer-add"]').trigger("click");
    await w.get('[data-testid="portainer-name"]').setValue("portainer-lab");
    await w.get('[data-testid="portainer-url"]').setValue("192.0.2.10:9000");
    await w.get('[data-testid="portainer-key"]').setValue(KEY);
    await submitForm(w, "portainer-submit");
    expect(w.text()).toContain("Nothing answers at 192.0.2.10:9000");
    await submitForm(w, "portainer-submit");
    expect(w.find('[data-testid="portainer-allow-http"]').exists()).toBe(true);
    expect(w.text()).toContain("This address uses plain HTTP");
    expect(api.find("POST", "/portainer-instances")).toHaveLength(0);
    w.unmount();
  });

  it("edits an instance without resending the key or the trusted certificate", async () => {
    const api = mockApi({
      "GET /portainer-instances": { body: [INSTANCE] },
      [`PATCH ${IPATH}`]: { body: { ...INSTANCE, name: "portainer-main" } },
    });
    const { wrapper: w } = await mountAs(ADMIN, "it");
    await w.get('[data-testid="portainer-edit-portainer-example"]').trigger("click");
    expect(w.text()).toContain("Lascia vuoto per tenere la chiave attuale.");
    expect((w.get('[data-testid="keep-pinned"]').element as HTMLInputElement).checked).toBe(true);
    await w.get('[data-testid="portainer-name"]').setValue("portainer-main");
    await submitForm(w, "portainer-submit");
    const body = api.find("PATCH", IPATH)[0]!.body as Record<string, unknown>;
    expect(body).toEqual({ name: "portainer-main", url: INSTANCE.url, allow_http: false });
    expect(w.get('[data-testid="portainer-success"]').text()).toBe("portainer-main aggiornata.");
    w.unmount();
  });

  it("asks for the key again before sending a new address", async () => {
    const api = mockApi({
      "GET /portainer-instances": { body: [INSTANCE] },
      [`PATCH ${IPATH}`]: { body: INSTANCE },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="portainer-edit-portainer-example"]').trigger("click");
    await w.get('[data-testid="portainer-url"]').setValue("https://portainer-new.example.test:9443");
    await submitForm(w, "portainer-submit");
    expect(w.text()).toContain("Enter the API key again");
    expect(api.find("PATCH", IPATH)).toHaveLength(0);
    w.unmount();
  });

  it("tests the connection and warns about an unchecked Portainer version", async () => {
    mockApi({
      "GET /portainer-instances": { body: [INSTANCE] },
      [`POST ${IPATH}/test`]: [
        { body: { version: "2.45.5", environment_count: 6 } },
        { body: { version: "2.50.0", environment_count: 6 } },
        { status: 502, body: { detail: "x", code: "certificate_changed" } },
      ],
    });
    const { wrapper: w } = await mountAs(ADMIN);
    const result = () => w.get('[data-testid="portainer-test-result-portainer-example"]').text();
    await w.get('[data-testid="portainer-test-portainer-example"]').trigger("click");
    await flushPromises();
    expect(result()).toContain("Connected to Portainer 2.45.5: 6 environments.");
    expect(result()).not.toContain("has not been checked");
    await w.get('[data-testid="portainer-test-portainer-example"]').trigger("click");
    await flushPromises();
    expect(result()).toContain("Portainer 2.50.0 has not been checked with Ferryway");
    await w.get('[data-testid="portainer-test-portainer-example"]').trigger("click");
    await flushPromises();
    expect(result()).toContain("Portainer presents a different certificate");
    w.unmount();
  });

  it("lists environments with type, linked node, duplicate engine IDs and unsupported types greyed", async () => {
    mockApi({ "GET /portainer-instances": { body: [INSTANCE] }, [`GET ${IPATH}/environments`]: { body: ENVIRONMENTS } });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="portainer-envs-portainer-example"]').trigger("click");
    await flushPromises();
    const env = (name: string) => w.get(`[data-testid="environment-${name}"]`);
    expect(env("local").text()).toContain("Docker (API or socket)");
    expect(env("local").get('[data-testid="environment-node"]').text()).toBe("node-example");
    expect(env("agent-free").text()).toContain("Portainer Agent on Docker");
    expect(env("agent-free").text()).toContain("No node");
    expect(env("agent-down").text()).toContain("Down");
    expect(env("clone").get('[data-testid="environment-duplicate"]').text()).toContain("Same engine ID as another node");
    for (const name of ["edge-site", "kube"]) {
      expect(env(name).attributes("data-supported")).toBe("false");
      expect(env(name).classes()).toContain("text-muted-foreground");
      expect(env(name).get('[data-testid="environment-unsupported"]').text()).toBe("Not supported");
    }
    expect(env("edge-site").text()).toContain("Edge Agent on Docker");
    w.unmount();
  });

  it("deletes an instance after the typed name and a step-up code", async () => {
    const api = mockApi({
      "GET /portainer-instances": [{ body: [INSTANCE] }, { body: [] }],
      [`DELETE ${IPATH}`]: { status: 204 },
    });
    const { wrapper: w } = await mountAs(ADMIN);
    await w.get('[data-testid="portainer-delete-portainer-example"]').trigger("click");
    expect(w.text()).toContain("type the instance name: portainer-example");
    await w.get('[data-testid="typed-name"]').setValue("portainer-example");
    await submitForm(w, "typed-submit");
    await confirmStepUp(w, "123456");
    const del = api.find("DELETE", IPATH)[0]!;
    expect(del.body).toEqual({ name: "portainer-example" });
    expect(del.headers["x-ferryway-totp"]).toBe("123456");
    expect(w.get('[data-testid="portainer-success"]').text()).toBe("portainer-example deleted.");
    expect(w.find('[data-testid="portainer-empty"]').exists()).toBe(true);
    w.unmount();
  });
});
