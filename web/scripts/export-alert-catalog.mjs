// Exports the alert message texts of every web catalog (alerts.events, alerts.severities,
// alerts.message, and the failure explanations: activity.reasons as reasons.backup,
// alerts.catalogReasons as reasons.catalog, alerts.checkReasons as reasons.check,
// alerts.restoreReasons as reasons.restore, alerts.migrationReasons as reasons.migration,
// alerts.portainerBackupReasons as reasons.portainer, alerts.restoreTestReasons as
// reasons.restore_test, reasons.second_copy, reasons.agent_update, reasons.stack_choice) to one JSON file, read by the central to
// write channel messages in each channel's language. Usage: node scripts/export-alert-catalog.mjs <output.json>
// (./dev alerts-catalog). Node strips the TypeScript types of the catalog files.
import { readdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const dir = join(here, "..", "src", "i18n", "locales");
const out = process.argv[2];
if (!out) {
  console.error("usage: node scripts/export-alert-catalog.mjs <output.json>");
  process.exit(1);
}

export function alertCatalog(catalog) {
  const { events, severities, message, catalogReasons, checkReasons, restoreReasons, migrationReasons, portainerBackupReasons, restoreTestReasons, secondCopyReasons, agentUpdateReasons, stackChoiceReasons } = catalog.alerts;
  return {
    events,
    severities,
    message,
    reasons: {
      backup: catalog.activity.reasons,
      catalog: catalogReasons,
      check: checkReasons,
      restore: restoreReasons,
      migration: migrationReasons,
      portainer: portainerBackupReasons,
      restore_test: restoreTestReasons,
      second_copy: secondCopyReasons,
      agent_update: agentUpdateReasons,
      stack_choice: stackChoiceReasons,
    },
  };
}

const result = {};
for (const file of readdirSync(dir).filter((f) => f.endsWith(".ts")).sort()) {
  const mod = await import(pathToFileURL(join(dir, file)).href);
  result[file.replace(/\.ts$/, "")] = alertCatalog(mod.default);
}
writeFileSync(out, JSON.stringify(result, null, 2) + "\n");
console.log(`wrote ${Object.keys(result).join(", ")} to ${out}`);
