# Overview with three views (requirements)

Owner decisions of 23 Dec 2026:

- The Overview has three views: **table** (the default), **calendar** of the copies, **docks**
  (stacks piled on the node that hosts them). All three exist; each user can customise them.
- The view is chosen in the user's own settings, never with buttons side by side in the page.
- The dark theme is a blue that leans to grey: neither the old navy nor black.

Everything below is a proposal of the approved draft, not an owner decision.

## Page

1. Heading: how many stacks have a recent copy, which ones do not, the next round.
2. Sections, each can be hidden and moved, except that **Stacks** cannot be hidden:
   - `fix`: what needs attention (stacks not healthy, nodes unreachable, open alerts, failed or
     skipped last round, repositories to verify). Shown only when there is something.
   - `stacks`: the chosen view.
   - `rounds`: next rounds. `destinations`: space. `repositories`: maintenance state.
3. Nothing the present page tells may disappear: stacks in no round stay visible (next copy "in
   no round"), as do disabled destinations and the last round.

## Views

- Table: columns `kind`, `health`, `last`, `days`, `next`, `size`, each can be hidden (the stack
  name stays); rows comfortable or compact; grouped by node, or problems first.
- Calendar: 7, 14 or 28 days; one cell per stack and day: copied (with the number when more than
  one), skipped, failed, nothing planned. A cell opens its details in place.
- Docks: one pile per node; an unhealthy stack or an unreachable node is marked with text and
  icon, never with colour alone.
- Backups run at any hour: no text calls them nightly.

## Preferences

- Stored on the account (`users.overview_prefs`), so they follow the user to another browser.
  Read and written through `/api/v1/me`; every role can change its own.
- Unknown values are refused; a missing value, or one of an older version, means the default.
- Saved at each change; one button puts the initial values back and can be undone.

## Data

`GET /api/v1/overview` gains, per stack: kind, health, node reachability, last complete copy,
next planned copy, size of the last copy, and the outcomes of the last 28 days with their time.
Days are cut in the browser's time zone, so the server sends times, not days. One query per
kind of data, whatever the number of stacks.

## Accessibility

WCAG AA contrast in both themes (`theme.test.ts`), full keyboard use, no horizontal page scroll
at 320 px, no meaning carried by colour alone.
