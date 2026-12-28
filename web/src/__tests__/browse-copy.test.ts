import { flushPromises } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { BackupCopy } from "@/api/types";
import CopyBrowser from "@/components/backup/CopyBrowser.vue";
import StepUpDialog from "@/components/StepUpDialog.vue";
import { browseApi, crumbs } from "@/lib/browseCopy";
import { mockApi, mountApp } from "./helpers";

const COPY = "0190a0b2-0000-7000-8000-000000000001";
const ROOT = "/data/volumes/example_data";
const ITEM = { kind: "volume", name: "example_data", path: ROOT };
const FILES = `GET /copies/${COPY}/files`;
const entry = (name: string, kind: string, size: number | null = null) => ({
  name,
  kind,
  path: `${ROOT}/${name}`,
  size,
  modified: "2026-12-10T03:00:00Z",
});
const id = (name: string) => `[data-testid="${name}"]`;

afterEach(() => vi.unstubAllGlobals());

/** ``later``: the answers to the folders opened after the first one. */
async function opened(later: unknown[] = [], items = [ITEM]) {
  mockApi({
    [`POST /copies/${COPY}/browse`]: { body: { ticket: "t1", items } },
    [FILES]: [
      { body: { path: ROOT, truncated: false, entries: [entry("conf", "dir"), entry("a b.txt", "file", 5), entry("now", "symlink")] } },
      ...later,
    ],
  } as Parameters<typeof mockApi>[0]);
  const copy = { id: COPY, created_at: "2026-12-10T03:00:00Z", snapshot_time: null } as BackupCopy;
  const { wrapper } = await mountApp(CopyBrowser, { props: { copy } });
  await wrapper.findComponent(StepUpDialog).props("action")("123456");
  await flushPromises();
  return wrapper;
}

describe("browse a copy", () => {
  it("opens the only volume at once and offers files and folders, not links", async () => {
    const wrapper = await opened();
    const rows = wrapper.get(id("browse-table")).findAll("tbody tr");
    expect(rows).toHaveLength(3);
    const links = wrapper.findAll(id("browse-download"));
    expect(links).toHaveLength(2);
    expect(links[1]!.attributes("href")).toBe(browseApi.downloadUrl(COPY, "t1", `${ROOT}/a b.txt`));
    expect(links[0]!.text()).toContain("zip");
  });

  it("walks into a folder and says so when it is empty", async () => {
    const wrapper = await opened([{ body: { path: `${ROOT}/conf`, truncated: false, entries: [] } }]);
    await wrapper.get(`${id("browse-table")} tbody button`).trigger("click");
    await flushPromises();
    expect(wrapper.text()).toContain("This folder is empty.");
    expect(wrapper.get(id("browse-trail")).text()).toContain("example_data");
  });

  it("asks for a code again when the ticket ended", async () => {
    const wrapper = await opened([{ status: 403, body: { detail: "x", code: "browse_expired" } }]);
    await wrapper.get(`${id("browse-table")} tbody button`).trigger("click");
    await flushPromises();
    expect(wrapper.find(id("browse-open")).exists()).toBe(true);
    expect(wrapper.get(id("browse-error")).text()).toContain("closed");
  });

  it("lists the items first when there are several", async () => {
    const wrapper = await opened([], [ITEM, { kind: "bind", name: "/srv/a", path: "/data/binds/srv/a" }]);
    expect(wrapper.get(id("browse-item-list")).text()).toContain("/srv/a");
  });

  it("cuts the path into steps from the item", () => {
    expect(crumbs(ITEM, `${ROOT}/a/b`).map((c) => [c.name, c.path])).toEqual([
      ["example_data", ROOT],
      ["a", `${ROOT}/a`],
      ["b", `${ROOT}/a/b`],
    ]);
  });
});
