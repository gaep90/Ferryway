// Italian left in English (P18): an Italian message equal to its English one is a text nobody
// translated, unless it holds no word (placeholders and punctuation only) or its key is listed
// below with the reason the word stays the same in Italian (product and protocol names, and the
// technical terms the Italian interface uses as they are). A listed key whose texts differ, or
// that no longer exists, fails too, so the list cannot go stale.
import { describe, expect, it } from "vitest";
import en from "@/i18n/locales/en";
import it_ from "@/i18n/locales/it";

type Tree = { [key: string]: string | Tree };

function leaves(tree: Tree, prefix = ""): [string, string][] {
  return Object.entries(tree).flatMap(([k, v]) =>
    typeof v === "string" ? [[`${prefix}${k}`, v] as [string, string]] : leaves(v, `${prefix}${k}.`),
  );
}

const NAME = "product or protocol name";
const TERM = "technical term the Italian interface keeps in English";

const SAME_IN_ITALIAN: Record<string, string> = {
  "app.name": NAME,
  "activity.system": NAME,
  "portainer.title": NAME,
  "browse.volume": TERM,
  "stack.definition.sources.portainer": NAME,
  "restore.wizard.portainer": NAME,
  "portainer.environments.types.3": NAME,
  "portainer.environments.types.5": NAME,
  "nodes.columns.docker": NAME,
  "nodes.dockerApi": NAME,
  "alerts.channels.kinds.telegram": NAME,
  "alerts.channels.kinds.email": TERM,
  "alerts.channels.form.mailPassword": TERM,
  "alerts.channels.form.mailSecurities.tls": NAME,
  "stack.components.volumeKind.nfs": NAME,
  "stack.components.volumeKind.cifs": NAME,
  "destinations.kinds.sftp": NAME,
  "destinations.kinds.ftp": NAME,
  "destinations.kinds.s3": `${NAME} (Garage, MinIO and "cloud" as in Italian usage)`,
  "alerts.channels.form.url": NAME,
  "alerts.channels.form.formats.json": NAME,
  "schedules.editor.pingPlaceholder": "an example address",
  "setup.admin.password": TERM,
  "login.password": TERM,
  "settings.password.title": TERM,
  "destinations.form.password": TERM,
  "destinations.form.authPassword": TERM,
  "stacks.kind.container": TERM,
  "overview.columns.stack": TERM,
  "overview.kind.compose": NAME,
  "overview.kind.portainer": NAME,
  "overview.kind.container": TERM,
  "stacks.badges.database": TERM,
  "stack.components.volumeKind.plugin": TERM,
  "destinations.form.host": TERM,
  "maintenance.unknown.columns.host": TERM,
  "destinations.form.bucket": TERM,
  "destinations.repositories.stack": TERM,
  "activity.filters.stack": TERM,
  "activity.columns.stack": TERM,
  "activity.detail.stack": TERM,
  "schedules.run.columns.stack": TERM,
  "restore.columns.stack": TERM,
  "destinations.stack.repository": TERM,
  "maintenance.repositories.columns.repository": TERM,
  "maintenance.unknown.columns.repository": TERM,
  "activity.types.backup": TERM,
  "nav.portainer": TERM,
  "backup.settings.title": TERM,
  "activity.log.title": TERM,
  "maintenance.activity.types.prune": `${TERM} (restic's command, as in the other Italian texts: "il prune")`,
  "alerts.channels.webApp": TERM,
  "restore.checkLevels.green": TERM,
  "stack.settings.no": "the same word in Italian",
  "migration.target.portainer": NAME,
  "portainer.backup.version": NAME,
  "migration.checkLevels.green": TERM,
  "migration.items.portContainer": TERM,
  "migration.items.stack": TERM,
  "migration.items.portainerStack": "\"in\" is the same word in Italian",
  "migration.kinds.container": TERM,
  "migration.kinds.volume": TERM,
  "migration.list.columns.stack": TERM,
};

// A message with no word left once placeholders are removed (`{name}: {state}.`).
const hasWords = (text: string) => /\p{L}/u.test(text.replace(/\{[^}]*\}/g, ""));

describe("[P18] Italian catalog", () => {
  const english = new Map(leaves(en as unknown as Tree));
  const italian = new Map(leaves(it_ as unknown as Tree));

  it("translates every message that holds words, except the listed ones", () => {
    const same = [...english]
      .filter(([key, text]) => italian.get(key) === text && hasWords(text))
      .map(([key, text]) => `${key}: ${text}`)
      .filter((entry) => !(entry.split(": ")[0]! in SAME_IN_ITALIAN));
    expect(same).toEqual([]);
  });

  it("lists only keys whose Italian is the English text", () => {
    const stale = Object.keys(SAME_IN_ITALIAN).filter((key) => !english.has(key) || english.get(key) !== italian.get(key));
    expect(stale).toEqual([]);
  });
});
