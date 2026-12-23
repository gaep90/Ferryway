// Copy the licence files of the npm packages that make up the built web interface into
// <out>/<package>@<version>/, for the central image (deploy/central/Dockerfile, web stage).
// Usage: node web-licences.mjs <package-lock.json> <out> <texts>
//
// Same selection as tools/notices/notices.py (npm_rows): every package-lock entry that is
// neither dev nor optional, plus the dev packages whose output is part of the bundle. A
// package that publishes no licence file gets the text of its upstream repository, kept in
// <texts>/<package>@<version>/ (deploy/licenses/npm, with its source); without one there, or
// with a selected package missing from node_modules, the build stops.
import fs from 'node:fs';
import path from 'node:path';

const BUNDLED_DEV = new Set(['tailwindcss', 'vite']);
const LICENCE_FILE = /^(licen[cs]e|copying|notice)/i;

const [lockPath, out, texts] = process.argv.slice(2);
if (!lockPath || !out || !texts) {
  console.error('usage: node web-licences.mjs <package-lock.json> <out> <texts>');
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
  const licences = (d) =>
    fs.readdirSync(d).filter((f) => LICENCE_FILE.test(f) && fs.statSync(path.join(d, f)).isFile());
  let from = dir;
  if (licences(dir).length === 0) {
    from = path.join(texts, `${name}@${entry.version}`);
    if (!fs.existsSync(from) || licences(from).length === 0) {
      console.error(`web-licences: ${name} ${entry.version} publishes no licence file: add ${from}`);
      process.exit(1);
    }
  }
  for (const f of licences(from)) fs.copyFileSync(path.join(from, f), path.join(dest, f));
  copied += 1;
}
console.log(`web-licences: ${copied} packages`);
