// Copy the licence files of the npm packages that make up the built web interface into
// <out>/<package>@<version>/, for the central image (deploy/central/Dockerfile, web stage).
// Usage: node web-licences.mjs <package-lock.json> <out>
//
// Same selection as tools/notices/notices.py (npm_rows): every package-lock entry that is
// neither dev nor optional, plus the dev packages whose output is part of the bundle. A
// package that publishes no licence file gets a PACKAGE-LICENCE file with the licence its
// package.json declares; a selected package missing from node_modules stops the build.
import fs from 'node:fs';
import path from 'node:path';

const BUNDLED_DEV = new Set(['tailwindcss', 'vite']);
const LICENCE_FILE = /^(licen[cs]e|copying|notice)/i;

const [lockPath, out] = process.argv.slice(2);
if (!lockPath || !out) {
  console.error('usage: node web-licences.mjs <package-lock.json> <out>');
  process.exit(2);
}
const base = path.dirname(path.resolve(lockPath));
const lock = JSON.parse(fs.readFileSync(lockPath, 'utf8'));
let copied = 0;
for (const [key, entry] of Object.entries(lock.packages)) {
  if (!key) continue;
  const name = key.slice(key.lastIndexOf('node_modules/') + 'node_modules/'.length);
  const shipped = !(entry.dev || entry.optional || entry.devOptional);
  if (!shipped && !(key === `node_modules/${name}` && BUNDLED_DEV.has(name))) continue;
  const dir = path.join(base, key);
  if (!fs.existsSync(dir)) {
    console.error(`web-licences: ${key} is in the lock file but not installed`);
    process.exit(1);
  }
  const dest = path.join(out, `${name}@${entry.version}`);
  fs.mkdirSync(dest, { recursive: true });
  const files = fs
    .readdirSync(dir)
    .filter((f) => LICENCE_FILE.test(f) && fs.statSync(path.join(dir, f)).isFile());
  for (const f of files) fs.copyFileSync(path.join(dir, f), path.join(dest, f));
  if (files.length === 0) {
    fs.writeFileSync(
      path.join(dest, 'PACKAGE-LICENCE'),
      `${name} ${entry.version} publishes no licence file; its package.json declares: ${entry.license}\n`,
    );
  }
  copied += 1;
}
console.log(`web-licences: ${copied} packages`);
