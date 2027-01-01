# Ferryway – status

Last updated: 2027-01-01

## A migration does not download images (31 Dec), out as 0.4.1 (1 Jan)
- From the first instance: a switch failed because Portainer's start downloaded a private image
  again. Owner: a migration is a move, with the same local images and everything the same; other
  behaviours are options.
- Written: all images are copied from the old node (the registry is a choice made with the arrival
  node); with a definition that asks for a download at every start, or one whose further files
  Ferryway cannot read, Portainer keeps the record and the agent creates the containers; in another
  Portainer the new stack gets `pull_policy: missing`; Portainer's refusal is named on the page.
- **Green with a real Portainer 2.45** (`FW_E2E_PART=routes`): `pull_policy: always`, image missing on
  the new node and its registry stopped. That run found that the stack's own network was not
  prepared; corrected, with a test.
- **Complete suites** (31 Dec): web 605, agent, migration with real Docker, central 2018 on PostgreSQL
  with the real restic, complete end to end: green. On SQLite 2019 passed and one failed
  (`test_repositories_unknown_snapshots_and_passes`): the log shows the maintenance pass ending well
  just after the test's 10 seconds, behind writes that took 2.8 and 3.6 s on a slow disk. It passes on
  its own; test and wait left as they are.
- Browser test and upgrade from 0.4.0 green (the database does not change; the upgrade test now
  expects a copy of it only when it does).
- Not tried: Portainer 2.39 with this route, the owner's own stack.
- **0.4.1 is out (1 Jan)**, on the owner's go: CI green on 8c0c499, tag `v0.4.1`, images for amd64 and
  arm64. On amd64 the published central was started with the compose file of the root; arm64 only
  built. Next: the owner updates the instance and its agents, and migrates again.

## Corrections from the first instance (30 Dec), go to main as 0.4.0 (31 Dec)
The owner's first instance runs 0.3.0 with real stacks. 26 corrections were collected and developed
together on the owner's go; the list is in the changelog under 0.4.0.
- Written: central, agent, web, manual, database revision 0022.
- **Nodes outside the network**, green with real Docker (`./dev e2e-remote`): a site and Ferryway on
  one port 443 behind nginx, the site still sees its visitors; the line cut during a copy (the stack
  is running, the backup ends by itself); a backup within the upload limit.
- **NFS**, green against a real Linux server, versions 3 and 4 (`./dev nfs-test`): exports open, for
  privileged ports, squashed, owned by another user, read-only, denied; then a repository written,
  pruned, checked in full and restored. Found on the way: a server with little memory closes the
  connection on requests over 64 KiB with version 4; Ferryway now sends 32 KiB. Not tried: a real
  NAS, Kerberos, 4.1/4.2, arm64, a full disk.
- **Portainer Edge Agent**: the Docker proxy, stacks and Edge Stacks tried on real Portainer 2.39.9
  and 2.45.5 with a throwaway script; Ferryway's own code only against the simulated Portainer.
- **Review** (30 Dec, the only one): six findings. Corrected, each from a failing test: a stack that
  comes back or arrives on a node joins its schedule; second copies also follow the destination of a
  schedule; another agent image needs a two-factor code; the public address stays while an install
  command holds it; names of stacks left out. Left as it is: saving a schedule with a waiting stack
  unticked counts as leaving it out.
- Browser test green (`./dev e2e-ui`).
- **Complete suites green** (30 Dec): web 602, central 1998 on SQLite and on PostgreSQL with the real
  restic, OIDC, data, agent, real Docker (restore, migration, across versions), upgrade from 0.3.0,
  agent update, nodes outside the network, complete end to end (80 minutes). On SQLite two tests
  that counted the alert types failed in the complete run; corrected and passed on their own.
- Owner's go of 31 Dec: merged into `main`, came out as 0.4.0.
- **0.4.0 is out (31 Dec):** CI green on 7559afc, tag `v0.4.0`, images for amd64 and arm64. On amd64 the
  published images were started and an empty 0.3.0 installation was upgraded with the compose file
  of the first instance; arm64 only built. Next: the owner updates the instance; then nginx on 443,
  a real NAS, a real edge node.

## Phase 3 (from 28 Dec), goes to main as 0.3.0 (30 Dec)
- Owner's go of 28 Dec: phase 3 in a separate branch, offline. `main` stays on 0.2.0.
- Block 1, automatic restore test (`docs/dev/phase3-restore-test-design.md`): agent, central, web and
  manual written. Agent proven with real Docker and restic (good copy, single-file bind, no space,
  repository damaged on purpose; no volume left). End to end green (`FW_E2E_PART=restore-test`): starts by
  itself, stack untouched, damaged copy alerted and closed by the next test. Its tests pass
  on PostgreSQL too.
- Block 2, second destination (`docs/dev/phase3-second-destination-design.md`), chosen per stack
  (owner, 28 Dec): central, web and manual written. Copy, cut and restart proven with the real
  restic on SQLite. End to end green (`FW_E2E_PART=second-destination`): copies arrive by
  themselves on an SFTP server, the main destination is disabled and replaced, its copy passes a
  restore test, then the way back. Its tests pass on PostgreSQL too.
- Block 4, open a copy and download from it (`docs/dev/phase3-browse-copy-design.md`): central, web
  and manual written, proven with the real restic on SQLite and PostgreSQL. Not tried in a real
  browser nor with a remote destination.
- Block 3, alerts by email (`docs/dev/phase3-email-design.md`): central, web and manual written,
  proven with a local SMTP server (STARTTLS, TLS, clear). Not tried with a real mail provider.
- Block 5, automatic agent updates (`docs/dev/phase3-agent-update-design.md`), on every node, with or
  without Portainer, right after the central (owner, 29 Dec): agent, central, web and manual
  written. Replacement cut at every step against a real Docker Engine 28 (`FW_IT_PACKAGES=selfupdate
  ./dev go-it`, four rounds). End to end green (`./dev e2e-agent-update`): a bad image brings the
  old agent back, a good one updates two nodes one after the other. Not tried: a download from a
  real registry, an agent installed through Portainer, arm64.
- Block 6 (`docs/dev/phase3-sign-in-design.md`): read-only API tokens and OIDC sign-in written (central,
  web, manual). OIDC proven with a real Dex (`./dev py-test-oidc`). The choices of the design are
  proposals. New users sign in too (owner, 29 Dec): created at the first sign-in, as observers and
  without a password; a taken name is refused, never linked. Not tried: Authentik,
  Keycloak, a real browser.
- Block 7, optional telemetry (`docs/dev/phase3-telemetry-design.md`): written, off by default. It has no
  receiver yet (`FERRYWAY_TELEMETRY_URL` empty), so it cannot be switched on: the owner decides.
- **Complete suites, on ecaf236:** green: web 583, agent (Go), central on SQLite with real restic 1936,
  OIDC with Dex, data path. Central on PostgreSQL 1933 with one failure, a real defect also in
  0.2.0: the migration sweep did not lock the rows it changes (two reminders; a migration being
  started could be cancelled by the expiry). Fixed starting from two failing tests; the migration
  flow tests pass again on both databases. The whole PostgreSQL suite was not run again.
- **Real Docker, on 7e2e2c9:** green: the five agent suites, the interface in a browser, the upgrade
  from 0.1.0. The whole end-to-end run stopped at the recovery and the upgrade from 0.2.0 at the
  migration check: both tests expected what was true before phase 3 (one repository per stack,
  agents that cannot migrate). Corrected; the recovery part and the upgrade from 0.2.0 are green.
- **Review (29 Dec):** seven defects, none of security, each reproduced by a failing test and fixed.
  The affected tests are green on SQLite and PostgreSQL with real restic; web 583; agent (Go).
  On the result: central on PostgreSQL with restic 1948 passed, 12 skipped; agent update green.
  The whole end-to-end run stopped at RT2: the test damaged the largest pack of the repository,
  which the tested copy need not use; it now damages one the copy uses. The next
  run passed everything up to the recovery, which started before the nodes were back from the
  central's restart: the test now waits for them.
- **Final runs, one at a time, with the OIDC change merged (29 Dec):** all green: end-to-end,
  browser, web, central with restic on SQLite (1958 passed, 10 skipped). The end-to-end run still
  logged "database is locked", so the load of other suites was not the cause there. A long write
  transaction now says whose it was. Two defects, both also in 0.2.0, each fixed from a failing
  test: the comparison of the catalog with the destinations, and the checks before a full restore
  through Portainer, held the write transaction while restic or Portainer answered. The central's
  suite, run with a probe for slow work inside a transaction, showed no other one in the code the
  tests cover. An earlier run had blamed the scheduled rounds, under the load of other suites: not
  seen again, not explained.
- On the corrected code: central on PostgreSQL with restic 1960 passed, 12 skipped. End-to-end
  passed (30 Dec), no "database is locked"; one migration transaction stayed open for 3.1 s, under
  the 5 s limit, cause not found. Upgrade from 0.2.0 and agent update passed on the same code.
- Owner's go of 30 Dec: phase 3 is merged into `main` and comes out as 0.3.0.
- **0.3.0 is out (30 Dec):** CI green on 2acda05, tag `v0.3.0`, images for amd64 and arm64. The
  published images were pulled and started from scratch on amd64 (central healthy, setup code
  given, agent reports 0.3.0); arm64 only built. Next: the owner's first instance.

## Phase 2 goes to main (28 Dec)
- Owner's go of 28 Dec: phase 2 is merged into `main` and comes out as 0.2.0, the version of the
  first real instance. `main` with 0.1.0 is merged here first; every suite and the whole
  end-to-end run again on the result before the merge.
- **Results on 4c69df0, all green:** lint; agent (Go); web 548; central on SQLite with real restic
  1849 passed, 9 skipped; on PostgreSQL 1809 passed, 49 skipped; data path with the real programs 4;
  agent against real Docker (`go-it`, `go-it-restore`, `go-it-migration`, `go-it-migration-cross`,
  `go-integration-backup`); whole end-to-end in one run, Portainer 2.45 (79 min); migration part on
  Portainer 2.39 (37 min); browser.
- **Upgrade from the published 0.1.0, green** (`./dev e2e-upgrade`, new): recorded data kept and the
  database copied, 0.1.0 agents still back up and are refused as migration nodes, agents replaced
  without a new enrolment, a 0.1.0 copy restored in place and into new volumes, the stack moved to
  the other node with the same data. SQLite and amd64 only: the upgrade was not tried on PostgreSQL
  nor on arm64.
- **0.2.0 is out (28 Dec):** CI green on df88bc1, tag `v0.2.0`, images for amd64 and arm64. The
  published images were pulled and started from scratch on amd64 (central healthy, setup page
  answers, agent reports 0.2.0). Next: the owner's first instance.

## Where phase 2 stands (23 Dec)
Work goes on in short tasks, at most two at a time, each closed with a commit and an update here.
- **Steps 1 and 2 are done.** `p2-fix-agent`, `p2-fix-central` and `p2-fix-web` are merged into
  `p2-integration`, web and central agree on every code, and the 49 defects of the phase 2 review
  were looked up one by one in the merged code (the place of the fix and its test, not a second
  review): all 49 have their fix, 47 a test that runs.
  - F1: the old stack found running again is stopped, or a critical alert says it was not. The
    migration page lists it (closed on 23 Dec, step 3).
  - F46 (manual) was checked by reading only. F49 (what e2e M7 and M8 prove) is a change of the e2e
    itself, written and never run.
  - F13 (space of the image export) has unit tests; the slow repository that showed it was not
    repeated against the agent.
  - Found open at the merge and closed: the central's half of F16 (a size that could not be read
    counted as 0), F19 (VLAN number added twice at the create) and F20 (image by digest announced
    as copied); the reason of a clean-up Docker refused in part (F17); the
    link from the waiting and "not running" alerts to their migration, with both nodes (F47).
  - A network whose chosen parent was not checked is not created: tested as a function only.
- **Not verified:** e2e, images, PostgreSQL, real restic and the Go integration tests on the merged
  tree. The new pages were not looked at in a browser. Portainer is simulated in the tests of F7,
  F22 and F24.
- **Step 3, central part, is done** (1f9fe2f, merged into `p2-integration`): Docker and Portainer
  nodes in every combination, Git updates paused and put back (also in a restore to another node),
  Portainer moves its own stack with `associate` + `start`. Revision `portainer_routes_backup`.
  - Tests: 298 passed, 4 failed on one fixture error, then three defects found and fixed, then only
    the 8 most affected files again: 200 passed. PostgreSQL: the revision tests only (3 passed).
  - Not verified: anything on a real Portainer (the `RepositoryAuthorizationType` field sent to 2.39
    comes from its source); a switch or restore closed by the recovery hold with a moved record or
    paused updates; the periodic `sync_all` during a move; half-made containers after a failed start.
  - Every migration and Portainer test file on 394ac83: 255 passed, 1 skipped, 1 failed. The failure was
    a wait of the test on a busy machine, corrected on `main` (`tests/agents.py::recv`), here with step 5.
- **Step 3, web and manual, is done** (ac10dbd): Docker and Portainer nodes can be chosen in every
  combination, with who creates the stack and what is lost; Git updates paused and put back are shown on
  the migration and restore pages, with "Try now"; the Portainer hint is hidden after a migration.
  - Fixed on the way: `portainer-retry` of a restore refused a pending put back; on `portainer_move` the
    page said to delete the original stack in Portainer.
  - Tests: full web suite 464 passed, before the last small commit; after it 3 files (36 passed) and the
    build. Python: 9 and 13 passed in the two files concerned.
  - Not verified: the pages in a browser, e2e, PostgreSQL, a real Portainer.
- Step 3: the e2e on Portainer 2.39 and 2.45 is done (24 Dec, "Routes on a real Portainer" below).
- Step 4, backup of Portainer's configuration: done, central and web (24 Dec, below).
- Next, in order:
  5. merge `main` (done, below; again for the Overview); 6. one review; 7. full suites and e2e, once.
- Owner answers of 22 Dec for step 3, which replace the defaults in `docs/dev/phase2-portainer-design.md`:
  two environments of one Portainer use `associate` + `start` at the switch, not `migrate`; Portainer's Git
  updates are suspended before the stop and restored at the end, else no switch; from Portainer to plain
  Docker the agent recreates the stack and writes no Compose file.

## Everything of phase 2 on one branch (23 Dec, `p2-integration`)
`p2-routes` and `main` (b1f59ac, with the two-pass backup) are merged in. Where the sides differed:
- A relocate stop cut by a restart of the agent is finished (phase 2); one with `keep_stopped` ends
  failed and still held (`main`).
- Database revisions: `main` ends at 0014 (the Overview's choices); `stack_migrations` is 0015,
  `portainer_routes_backup` 0016. Only the two files change, everything else names them by name.
- **Defect closed: the final copy of a migration could start from the hot pre-copy**, and restic
  would then keep old content for a file written through a memory map. The central named the hot
  snapshot itself; without a parent the agent sent none, and restic chose one. Now the parent is the
  last copy made with the stack stopped, else every file is read (`--force`).
  - The price: a stack never copied while stopped is down for the whole reading, and the switch is
    undone if that takes more than its maximum downtime.
- The two kinds of hot snapshot stay apart: `fw-kind=hot` is no copy and the next forget removes it;
  `fw-copy=precopy` is in the catalog and goes when the migration ends.
- A backup skipped because of a migration showed a raw code: it has a text now.
- **The final copy is now as safe as a backup** (24 Dec): it reads everything with the stack's option
  on, when the hot pre-copy (which reads every file and compares it with the last copy) found a file
  changed without a sign or could not compare, and when nothing was checked in the last 24 hours.
  Rule: `docs/dev/phase2-central-design.md`, point 38. The page gives the reason before the switch.
- **Defect closed: the undo's stop on the new node** started the stack there again when it failed; with
  that node then lost, the old one could be started too. It now has `keep_stopped`. The restore on
  another node sends the same stop without it (`restores/service.py`, step `arrival_stop`), but has no
  start on the old node without an answer from the new one (read in the code, no test).
- **Defect closed: "Try again" right after a return checked nothing**, because the central did not know
  yet what the stack had on the node it came back to. It asks that node first (point 39).
- **Leak closed:** the agent's journal kept the values of network labels and options for days (result of
  `migration.source.check`). They leave it as soon as the central has the result.
- **`subnet_overlap` in the end-to-end test was a defect of the product**, not of the fixture: an
  external network made without a subnet has the first of Docker's, taken on the other node too. It
  gets a free one there (`new_subnet`), or the network already there is used (`other_subnet`), once
  the user accepts it. Subnets somebody wrote stay red.
- A database made by an earlier build of this branch must be created again: its revision numbers
  now mean something else.
- Checked on 23 and 24 Dec, targeted files only: `go-lint`, `go-test`, `py-lint`, `web-build`;
  `web-test` 502 passed and 1 failed (alert catalog not generated again; after that its file and
  `codes.test.ts` passed); Python 71, 228 (8 skipped, every `test_migration_*` and `test_recovery_copy.py`), 349 (3 skipped) and
  178 passed; `go-integration-backup` once, with real restic.
- Checked again on 24 Dec after the fixes above: every `test_migration_*` 223 passed, 2 skipped;
  `web-test` 505 passed; `web-build`, `go-test`, `go-lint`, `py-lint`; the end-to-end runs below.
- **Not verified:** full suites, PostgreSQL (the renumbered revisions too), the other parts of the
  end-to-end test, the merged pages in a browser. The end-to-end runs do not show the new cases by
  name: option on, hidden change, failed stop on the new node (unit and central tests only).
- **`main` with the new Overview (0441fd4) merged on 24 Dec.** Open migrations are shown above the
  sections of every view, whatever the user hid. `py-lint`, `web-test` (519) and `web-build` passed;
  six central files 71 passed; the revisions and the Overview on PostgreSQL passed. No browser yet.
- `go-integration-backup` ignores `FW_IT_PREFIX` (always `fw-bit-*`): two checkouts cannot run it
  together.

## Routes on a real Portainer (23 Dec, `p2-routes`, merged)
- **Proven in separate runs on 2.45.5 and 2.39.9:** move inside one Portainer with Git polling and
  webhook, rollback, return with the data, Portainer to and from Docker, Docker to Docker, two
  Portainer instances, Git updates fired on a stopped stack, restore of a Git stack on another node.
  On 2.45 the secret sweep covered the Docker routes only.
- Four product or build defects and one intermittent test fixed; the simulated Portainer corrected.
- **Complete `migration` part green on both lines** (24 Dec, `p2-integration`, secret sweep included):
  2.45.5 in 46 minutes, 2.39.9 in 52. On 2.45.5 four runs failed before, each for a cause found and
  closed: a helper `main` had removed, "Try again" after a return, the labels in the agent's journal
  (twice: the first fix was incomplete).
- **Not verified:** whole suites, PostgreSQL, web and e2e-ui tests on this branch.

## The one review of phase 2 (24 Dec) and its fixes
One reader, on what the review of 22 Dec had not seen: 1 serious defect, 2 medium, 3 minor, every one
reproduced by a test that failed before its fix. No way found for the final copy to keep old content.
- **Serious: a reverse proxy's own 404 was read as "Portainer deleted the stack"**, while Portainer
  restarts. Git updates were not paused (the old stack could start next to the new one), their saved
  settings were dropped, and a rollback started the old node too early. Only a 404 with Portainer's
  JSON error counts now; anything else is "no answer".
- Medium: the new node was not asked about a recreate by the agent when Portainer could have taken the
  definition, so a refusal came after the stop. And "Start on the old node" could wait for a whole
  backup of Portainer's configuration: 30 seconds at most now.
- Minor: 502, 503 and 504 of a proxy mean "ask again" where the stack is stopped; what the agent would
  refuse no longer blocks a stack Portainer moves itself; an unexpected error in the backup of
  Portainer's configuration marks only the destinations without the new copy.
- Every Portainer, migration and restore test file after the fixes: 493 passed, 5 skipped; `py-lint` clean.
- **Accepted limits:** a second switch within 24 hours of the last checked copy compares nothing again
  (point 38). A node unlinked from Portainer keeps the paused Git updates "to put back", with "Try now"
  on the page. A central rebuilt from a catalog saved in the seconds between the pause and the stop
  puts the updates back on the old node once the recovery is confirmed.
- **Not read by the review:** most of the web, the end-to-end scripts, the parts of the migration
  service unchanged since 22 Dec.

## Full suites of 24 Dec: the waits that ran out, and why
On `1df2e1e`: Go lint, tests and race passed; `py-test-data` passed; SQLite 7 failed of 1,840, PostgreSQL 1
of 1,838 (another one), all a wait that ran out, 6 of the 7 while a test connects its first node.
- **Found: a list in `tests/test_migration_flow.py` kept the environment of every migration test**, about
  60,000 objects each, over 400,000 in one worker after two minutes. And the collection after each test ran
  before pytest let go of the test's fixtures, so an application was collected in the middle of a later test.
  Tests only, not the product. The same kind of defect as on 22 Dec ("Slowness under load").
- Fixed: the list holds the running test's environment only; the collection runs when the test has really
  ended; a new check in `tests/conftest.py` fails when a test leaves its application in memory (seen failing
  with the old list). The collection's place is wrong on `main` too: it arrives with this branch.
- **Full suites again on `1d2b8ef`, one at a time:** web; SQLite 1,840 passed, 9 skipped, 44 min (it was 53);
  PostgreSQL 1,838 passed, 11 skipped; `py-test-data`; agent with Docker (backup, restore, migration);
  `e2e-ui`. None of the 8 failures came back.
- **`e2e` on 2.45.5 failed after 82 minutes, a real defect:** a write transaction gave up after 5 s
  ("database is locked") at the last step of a migration's checks, and nothing ran it again: the
  migration stayed in `switch_checking` until a restart. Fixed: the sweep runs again checks that stopped
  halfway; the outcome of a single operation (a start by hand) is stored on a later try. Seen failing
  first. The restore service already looked again at its checks at every sweep.
- **`FW_E2E_PART=migration` on 2.45.5 then found a second defect:** after a return, the next switch was refused
  as "the definition changed" with nothing changed. The definition read on the new node differs a little, its
  Compose hashes do not, so no inventory read it again on the old node, and the pre-copy planned with the new
  node's version. It depends on when the new node's inventory arrives. Fixed: the pre-copy reads the definition
  first, as the switch does (test seen failing in that order). The message now says to make the pre-copy again:
  the checks alone did not help.
- **Last round on `09bfd57` (26 Dec), all green:** web 548 passed; migration and engine tests on SQLite with
  restic 250 passed, 1 skipped; on PostgreSQL 248 passed, 3 skipped; `FW_E2E_PART=migration` on 2.45.5 in 37 minutes.
  Before it, with the same fixes: migration and portainer-backup on 2.39.9, recovery on 2.45.5; portainer-backup
  on 2.45.5 was green one commit earlier (`9a52349`). **Not done:** the whole suites and one single full e2e after the last
  two fixes; they ran whole on `1d2b8ef`. What is left is the merge into `main`, which waits for the owner.
- **Not known:** which task kept the database for 5 s. The log now names it and says for how long, and
  every e2e run prints those lines.
- `test_a_waiting_transaction_is_not_starved` also counted the time to open a connection, which comes
  before the queue: shown with a slowed open (10 passed it, 2 in the queue), connections now open first.

## Backup of Portainer's configuration, web part (24 Dec, `p2-portainer-web`, merged)
In Settings, on each instance: state per destination, next run, settings, "Back up now", copies and
the guided restore; below, the copies of removed instances; a repository that vanished starts again
only when an administrator asks.
- `web-test` 548 passed, `web-build`, `py-lint`; the central's files on the backup, the alerts and the
  codes 107 passed, 2 skipped. Looked at in Chromium with invented data, light, dark and 320 px wide.
- **Not verified:** these pages against a real central; a download of many megabytes (the browser
  holds the whole file in memory; the limit is 2 GiB).

## Backup of Portainer's configuration, central part (24 Dec, `p2-integration`)
Part 2 of `docs/dev/phase2-portainer-design.md`, everything except the web (branch `p2-portainer-web`).
- **Built:** the archive asked with a derived password, checked, written with restic by the central to
  every destination; schedule, late run, retries, retention, weekly check, recovery hold, alert
  `portainer_backup_failed`; put off during a migration step or a restore on another node, which in
  turn wait for a running backup before their first stop; API, `ferryway-recover
  portainer-backup-password`, manual. After a restored Portainer an alert (`portainer_stack_elsewhere`)
  tells of every stack it has on a node the stack left.
- **Beyond the document:** `GET /portainer-backups/removed`; `status` of a copy; `recreate` in "Back up
  now" for a vanished repository; an archive that comes back in clear is refused.
- Snapshots the catalog does not know after a recovery are not adopted: they stay until removed by hand.
- **Tests:** the new e2e part `FW_E2E_PART=portainer-backup` (PC1 to PC4, secret sweep included) is green
  on 2.45.5 and on 2.39.9, about 8 minutes each; seven runs on 2.45.5 failed before it, all for mistakes
  of the test script or its helpers. The 15 Python files concerned, with real restic: 349 passed.
  PostgreSQL, 5 files: 70 passed, 3 skipped (two need restic, one is about SQLite). After them only
  what the log says of an unexpected error changed: its file 32 passed, 2 skipped, and the e2e part
  green again on 2.45.5.
- `tests/e2e/fwe2e.py`: a 2FA code of the step before is no longer used (refused once on a busy machine);
  every e2e part uses it, only this part ran with it.
- **Not verified:** whole suites, the full e2e, the pages of the web against this API; on a real
  Portainer, the late run, a backup during a migration or a restore, and the notice after a restore.

## Overview with three views (`overview-views`, 23 Dec)

Requirements: `docs/dev/overview-views-design.md`. Table, calendar and docks, chosen by each user
in **Customise the Overview** (user menu, `/settings/overview`) and stored on the account
(migration 0014, `PATCH /auth/me`). `GET /overview` has a row per stack with 28 days of outcomes,
and the next rounds. The dark theme is the blue-grey the owner approved, on every page.

- Looked at in Chromium with invented data: dark, light and 320 px wide, no page overflow.
- Nodes, stack and backup pages looked at in dark with the new colours; the rest of the pages not yet.
- Suites: web 332 passed; central 1394 passed on SQLite and 1393 on PostgreSQL, one failure each,
  both fixed and rerun alone (the full suites were not repeated); browser end-to-end passed before
  the two fixes. The API end-to-end was not run for this branch.
- The SQLite failure: the list of users showed everyone's Overview choices; now only `/auth/me`
  has them. The PostgreSQL failure was in the test: it wrote an operation for a node that is not
  connected, and the central's sweep (every 5 s) made it "outcome unknown" when it came in the
  middle. Reproduced by forcing the sweep; these tests now run without it.

## Two checks for P17 and P18 (24 Dec)

`test_invalid_bodies.py`: no write route answers a refused body with the values it was sent (seen to
fail with the defect put back). `template-texts.test.ts`: no text written straight into a page.
Both found nothing to fix. What is left for P17 and P18 is in `docs/dev/acceptance-matrix.md`.

## Two-pass backup (`hot-pass`, 23 Dec)

Every copy of every stack, databases included, reads the data once with the stack running, then
stops the stack briefly and copies the differences; only the second pass is a backup (owner
decisions of 23 Dec). Agent, central, web, manual, migration 0013.

- First pass: `restic backup --force`, tag `fw-kind=hot`, at most 24 h, outside the downtime limit.
  It is never listed, restored or used as a parent, and the next forget removes it. If it fails
  the stack is not stopped (new failure code `hot_pass`).
- Second pass: parent = the last real copy. Everything is read again for a first copy, with the
  stack's option **Read everything again while stopped** (off by default), when the first pass
  finds a file changed without a new date, size or inode, and when that comparison fails.
- Why the hot snapshot is no parent: with restic 0.20.0 a write through a memory map did not move
  the file's date, and the second pass stored the old content without an error (throwaway
  volumes, 23 Dec). `go-integration-backup` now copies a file that is being written this way.
- Speed: measured by the first passes of the node; the fixed 20 MB/s and the wrong calculation
  (unchanged data counted as sent) are gone. Without a measure the page says so.
- The comparison after a restore of the central leaves the first passes out (found by the end-to-end
  run: it called them unknown snapshots).
- Checked on 23 Dec: linters, agent, web, central on SQLite and PostgreSQL, real restic,
  `go-integration-backup`, browser end-to-end. API end-to-end passed in parts, not in one run:
  stages 3 and 4 and the rounds, then faults and restores, then the recovery after its fix.
- Not checked: a real database under load, a slow remote destination, an older agent or central
  against this version.
- Accepted: a file that changes without a sign between the first pass and the stop is copied with
  its old content; the next copy finds it. The option of the stack closes this.
- The write grant of a backup now lasts up to a day more; it still ends with the operation.
- Compatible both ways: an older agent ignores the first pass, an older central does not ask for it.

## State
Phase 1. Stages 0–4 done. Stages 5, 6, 7, 8, 9, 10 and 11 built in parallel tracks and
integrated on `main` (11–13 Dec), with the new sidebar navigation and blue theme. Stage 12
closing in part (shared leak suite, i18n checks, browser walk of every screen, e2e recovery
proofs). The five owner decisions of 11 Dec that change code are merged and reviewed (15 Dec).
Final runs: SQLite, Go, web, images, e2e and e2e-ui passed on 34fbf19; PostgreSQL and real
restic passed in full on 7cdb07b after three test-only fixes, now merged.
The owner decisions of 15 Dec are built and reviewed (16 Dec): "Remove from catalog" for a
destination that can no longer be reached (since 17 Dec only once disabled), "Delete these
copies" for the copies a destination change left on an old destination, the copy history
leaving with an emptied destination, the licence (AGPL v3, `LICENSE`), and the Python suites in parallel worker processes.
**Pushed** (16 Dec) after the fix below for starved SQLite write transactions. Also on `main`:
the brand kit from the owner's designer (`branding/`), the top navigation bar with group menus,
the Space Grotesk and Inter fonts, the sign-in picture and the access-denied page.
P1 and P13 proven on the second Portainer line (16 Dec, `v0-portainer239`):
`FW_PORTAINER_VERSION=2.39 FW_E2E_PART=portainer ./dev e2e` runs stage 4 and the restore on
Portainer CE and Agent 2.39.9 (latest 2.39 patch) and passed with no product change; the same
part selector passed on the default 2.45.5.
Merged into `main` on 22 Dec: `v0-notices`, `v0-portainer239`, `v0-forget-disabled`,
`v0-p17p18`, `fix-remnant`, `fix-stall`, the fixes of the review of `main` (25 points),
`v0-bundled-licences` and `v0-restore-step`. Every suite passed (23 Dec, next table); **pushed**
on 23 Dec.

Phase 2 (migration of a stack between nodes) is built in three tracks (agent, central, web)
and integrated on the branch `p2-integration`, not yet on `main` (below, "Phase 2
integration").

## Done
- Stage 0: 12 checks of external tools, `spikes/stage0/REPORT.md`.
- Stage 1: repository skeleton, `./dev` (toolchains in containers), CI workflow file.
- Stage 2: database + migrations (SQLite, PostgreSQL), master key + HKDF keys + encrypted columns,
  private CA, setup wizard with setup code, users with mandatory TOTP, sessions, roles, step-up,
  lockout, audit log, expiry, single instance, security headers; web UI for setup, login, users,
  audit, settings (en/it); `tools/recover` derivation with shared vectors. 194 Python tests
  (SQLite), 192 (PostgreSQL), 46 web tests. Design: `docs/dev/stage2-design.md`.
- Owner decisions of 10 Dec recorded in the private specification (local only).

- Stage 3: agent channel behind Caddy (client certificates), one-time enrolment tokens (strictly
  single use, owner decision), 90-day node certificates with renewal, revocation, protocol
  negotiation, heartbeats; Go agent with CA pinning, reconnect, renewal rollback, Docker health;
  Nodes page; deploy files; `./dev e2e` and `./dev e2e-ui` (Playwright). 244 Python tests (SQLite),
  242 (PostgreSQL), 63 web tests. Design: `docs/dev/stage3-design.md`.
- Public docs: `docs/architecture.md`, `docs/security.md`. Stage 4 tool checks: `spikes/stage4/`.

- Stage 4: inventory, definitions (config-hash drift, include/exclude), Portainer instances and
  agent installation through Portainer. Design: `docs/dev/stage4-design.md`.
- Integration of 11 Dec (`main`, one Alembic line 0001–0006):
  - Stage 5: destinations (local/NFS, SMB, SFTP, FTP/FTPS, S3), supervised `rclone serve
    restic` per destination behind Caddy, repositories, data grants checked per request.
    `docs/dev/stage5-design.md`.
  - Stage 6: backup, agent side (journal, stop/copy/restart, health rule, service container
    with restic) and central side (queue, locks, preparation, results, copies, metadata
    snapshot, orphan scan, Activity page). Stage 5 grants and a stage 5 adapter
    (`destinations/backup_storage.py`) are wired in. `docs/dev/stage6-design.md`.
  - Stage 10, agent side: the `restore.*` operations; one long-operation slot per node shared
    with the backup. The central side of the restore is not built. `docs/dev/stage10-design.md`.
  - Stage 11: catalog copy to every enabled destination (`<root>/catalog`), restore of an
    installation from the setup screen, comparison report. `docs/dev/stage11-design.md`.
  - Images: central with restic 0.20.0 and rclone 1.76.1 and a `/ferryway` tmpfs; agent with
    restic 0.20.0 and Compose 5.8.0.
  - Checks passed on the integrated `main`: py-lint, py-test (+restic), py-test-pg, py-test-data,
    go-lint, go-test, go-it, go-integration-backup, go-it-restore, web-test, web-build, images,
    e2e, e2e-ui.
  - `./dev e2e` now runs real backups after stage 4 (`tests/e2e/backup.py`, about 8 of its
    15 minutes): acceptance tests P4 (manual part), P5, P6 (agent kill and node power loss),
    P7, P8, P9 and the data part of P3, on a local-folder and an SFTP destination, files checked
    by restoring with plain restic. One product bug surfaced and is fixed: the operation page
    stopped polling while the central's metadata step still ran. The node engines now keep
    `/run` on a tmpfs (a killed engine did not start again otherwise).

- Fixer pass after the integration review (11 Dec): host-access rule of the recreate
  (shared namespaces and volumes of outside containers, file secrets and configs, custom
  seccomp/AppArmor profiles), data restore into host directories (no device nodes or
  setuid files), restore ids kept on disk, copies a node cannot fake (reused or unverified
  snapshot ids, metadata snapshots adopted only when their content is the central's, orphan
  scan over every snapshot), post-restore start of the destinations and recovery of backups,
  pinned SFTP key in the restore wizard, secrets typed again after a key or CA change, row
  locks on PostgreSQL, admission window 180 s, step messages as translated codes. Designs:
  stage 6 items 30–33, stage 10 points 24 and 29.

- Integration of stage 7 and the web UI track (12 Dec, `main`, Alembic line 0001–0008):
  - Stage 7: alerts (16 events of the specification plus `catalog_copy_failed`), dedupe and
    "resolved" messages, Telegram and generic webhook channels (HMAC), retries, health endpoint
    `/api/v1/health`, heartbeat ping sender (for stage 8), Alerts page. `docs/dev/stage7-design.md`.
  - Web UI: sidebar with groups (Overview; Work; Infrastructure; System), collapsible, drawer on
    phones, own blue `--fw-*` tokens with a contrast test; Alerts entry with the unread count.
  - Wired: stage 6 backup hooks (raise and resolve), unknown outcome (alert worker), unknown
    copies, catalog copy failures (stage 11), node and certificate events, failed sign-ins.
    Revision `0008`: unique index on backup copies (repository, data snapshot).
  - Review fixes (12 Dec): closing messages say why ("resolved", "closed by an administrator",
    "no longer monitored"), failure reason and operation link in messages and on the alert
    page, whole-address rule for stored channel secrets, 12 s overall request deadline,
    `retry_after` validated, dead channels no longer block a run, round summary grouped by
    outcome (`RoundStack.outcome`, for stage 8), acknowledged unknown copies, race fixes.

- Integration of stage 8 (13 Dec, `main`, Alembic line 0001–0009):
  - Stage 8: backup rounds (ordered stacks, time, days, zone), scheduler with missed and
    stalled runs recorded skipped, one lane per node and at most `max_parallel_nodes` lanes,
    run now, cancel, end-of-run summary, heartbeat ping, after-run hooks (stage 11 catalog
    copy); Rounds pages and a Rounds section on the stack page. `docs/dev/stage8-design.md`.
  - Wired: stage 7 alerts through `notify/schedule_hooks.py` (savepoint per alert), the stage 7
    ping sender and URL rule, the scheduler loop under the health check, `skipped_*` reason
    texts. Revision `0009`: the round tables.

- Integration of stage 9 (13 Dec, `main`, Alembic line 0001–0010):
  - Stage 9: per-stack retention with an installation default, forget by snapshot id after
    each round and in the weekly window, prune, weekly rotating integrity check (8 subsets,
    full read on demand), catalog repositories checked too, unknown snapshots stored,
    acknowledged or deleted, pins, maintenance passes; Retention tab, Settings → Maintenance,
    repository maintenance on Destinations. `docs/dev/stage9-design.md`.
  - Wired: stage 7 alerts through `notify/maintenance_hooks.py` (`integrity_check_failed`
    with reason and number of errors, a catalog variant without a stack, `unknown_copy` and
    its close hook; one alert per unknown snapshot between stages 6 and 9), the forget as
    stage 8's first after-run hook, the window waiting for rounds, maintenance loops under
    the health check. One repository lock: stage 6's stale-lock unlock now also takes the
    in-memory layer. Revision `0010`.
  - SQLite connections open shielded from cancellation (the random "unclosed database"
    warning of the full suite).
  - P14 (8 months, about 17 minutes) is marked `slow` and left out by default
    (`./dev py-test-restic -m slow tests/test_retention_p14.py`).

- Integration of stage 10, central side (13 Dec, `main`, Alembic line 0001–0011):
  - Stage 10: restore plans and checks, modes 1 (in place, safety copy), 2 (new volumes) and
    3 (whole stack on another node: origin held, rollback, identity switch, remnants stopped
    again), Portainer route, central restart recovery; agent `stack.stop` / `stack.start` with
    holds, `restore.data.check`, `restore.stack.check`, results in the journal; wizard,
    progress page, Restore menu page. `docs/dev/stage10-central-design.md`.
  - Wired: stage 7 alerts through `notify/restore_hooks.py` (`stack_not_restarted` with a
    restore variant and reason, `stack_restarted`, the new one-shot
    `stack_running_on_left_node`), stage 9 keeps the copies of started restores
    (`copies_in_use`), the restore's repository locks taken under the repository row lock like
    maintenance's, restore sweep under the health check. Restores section on the stack page,
    "Restore" per copy, restore links on the Activity and operation pages. Revision `0011`.

- End-to-end proofs of wave B (13 Dec, `./dev e2e`, `tests/e2e/rounds.py`, `restore.py`):
  - Rounds: P4 (scheduled part), P11 (two stacks of a node never down together, Docker
    events, with a parallel node as positive control), heartbeat (success address once, never
    the failure address), stage 9 forget after the round (checked with restic), P10 (central
    off at the round time: run `skipped` `central_off`, `round_skipped` alert, failure address
    once, nothing started late).
  - Restore: P12 (mode 1: type, mode, owner, time, SHA-256 and links of every file back to the
    copy), mode 2 (new volumes, stack untouched), P13 by the agent's Compose route (new node,
    no Portainer) and by the Portainer route (Portainer CE in the arrival engine).
  - P14 (`-m slow`) passes on `main` (18.5 minutes).
  - Fixed: the Portainer route sent its health check before Portainer had deployed the stack
    (Portainer 2.45 answers the create first); a completed mode 3 rollback showed as failed.
  - Browser test: a round made in the editor, Restore and Activity pages, Italian labels.

- Owner decisions of 11 Dec merged (15 Dec, from `track-decA`, `track-decB`, `track-decC`,
  then the review fixes `fin-code`, `fin-web`, `fin-bugs`, `fin-docs`; Alembic line 0001–0012):
  - A container's bind on `/var/lib/containerd` (or below it) can be backed up; a restore never
    writes into it, below it or above it, and such a bind is restored into a new volume.
  - A stack with nothing to copy gets a definition-only copy in its round; retention always
    keeps the newest copy with data. Migration `0012` adds `definition_only` in place.
  - An incomplete copy (unreadable files) fails the round: the heartbeat ping is not sent; the
    run page shows the copy failed with "Back up now" for the stacks that did not succeed.
  - A stack's destination can change while it has copies: move (restic copy, read-back,
    switch, removal of the old copies) or keep, chosen every time, never preselected
    (`docs/dev/destination-change-design.md`). No change while a restore of the stack is open;
    a refused move removes the repository row it created; the safety copy of an in-place
    restore of a kept copy goes to the stack's current destination under a lock the restore
    takes. Moves racing a destination delete answer 409. `destination.change` operations are
    purged 180 days after they end.
  - A destination with linked stacks cannot be deleted; an emptied one (no stack, no copy left)
    can, its repository rows with it, and the delete is refused while work uses it.
  - Recovery hold: a central rebuilt from the catalog keeps rounds, backups, forget/prune,
    checks, catalog copies and moves suspended until an administrator confirms (step-up) that
    the old central is off.
  - Also fixed in the review: rclone readiness no longer erases a newer destination test
    result (the intermittent `test_observers_get_no_server_messages`).

- Owner decisions of 15 Dec built (16 Dec, from `t15-forget`, `t15-oldcopies`, `t15-pyfast`,
  then the review fixes on `main`):
  - **Remove from catalog** (`POST /destinations/{id}/forget`): admin, destination name typed,
    step-up code, audited (success and every refusal). Only while the destination is disabled
    (owner decision of 17 Dec: a failing one is disabled by hand first), no stack links
    to it and no work uses it. Its copies (any state), unknown snapshots and repositories
    leave the catalog; no restic or rclone command runs. The answer
    and audit count only copies that were not already forgotten.
  - **Delete these copies** (`POST /stacks/{id}/old-copies/delete`): admin, stack name typed,
    step-up code, audited. Forgets every copy of the stack on an old destination (the
    protected ones too; pinned, in-use and metadata-pending copies refused), then prunes.
    Review fixes: a run that stops halfway (central restart, failed forget, failed second
    listing) leaves its copies listed and a new request finishes them; refused on a disabled or
    failing old destination (`destination_disabled`, `destination_failing`, also checked when
    the job starts, before rclone or restic); a skipped prune on a repository to verify says the
    space waits for a passing check (`old_copies_space_after_check`); a repository removed from
    the catalog meanwhile answers 404 instead of a 500.
  - Deleting an emptied destination removes its copy history; operations keep their row.
  - Licence: AGPL v3 in `LICENSE`, no source headers.
  - Python suites in parallel worker processes (`FW_TEST_WORKERS`, default 4; separate
    databases, port blocks, paths and container names per worker).

- A stack started again on the node it left (22 Dec, `fix-remnant`; stage 10 central design,
  point 31): the central stops it there again, recreated containers included, and the agent keeps
  the first hold. If that stop does not succeed (or has no outcome for 1 h), the critical alert
  `stack_running_on_two_nodes` opens until the stack is seen stopped there or the claim ends.
  `FW_E2E_PART=restore ./dev e2e` passed on that branch. Open: a stack started by hand can run up
  to 10 minutes, until the next inventory; the agent stops nothing by itself while the central is
  unreachable; a stack that moves back to a node where its old containers were removed keeps a
  stale hold, which refuses backups and in-place stops until the daily prune or an agent restart.

## Phase 2 integration (16 Dec, branch `p2-integration`)
- Contract `docs/dev/phase2-design.md` (commit on `p2-contract`), then `p2-agent`, `p2-central`
  and `p2-web` merged in that order with `--no-ff`, then `main` merged in (SQLite write queue,
  definition read logging; the top bar and fonts were already in the contract's base). No
  Alembic renumbering was needed (`main` ends at 0012, phase 2 adds 0013) and no proto change
  came from `main`.
- Fixed at integration (each in `phase2-design.md`, "Integration notes"): web alert texts for
  the migration events; a repository never created no longer blocks the checks, and the hot
  pre-copy opens it first; protobuf maps in the inventory and in child results (a macvlan
  network with an auxiliary address made the node's inventory fail); check row params as the
  web reads them (ports, architecture, macvlan candidates, disk sizes, image users); the
  rollback on the Portainer route now prunes the arrival stop's hold (backups of the stack were
  refused as held after a later switch).
- End-to-end proofs M1–M8: `tests/e2e/migration.py` (`docs/dev/acceptance-matrix.md`, "Phase 2
  proofs").
- Review of the integrated branch (16 Dec), every critical, high and medium finding fixed
  with tests (`central/tests/test_migration_safety.py`, units in `test_migration_units.py`),
  details in `docs/dev/phase2-design.md`, "Review fixes":
  - Portainer route: stage 10's deploy wait reused (`portainer/settle.py`); a deployment that
    does not end leaves the stack down on both nodes (`portainer_deploy_unknown`) instead of
    starting the old one; the rollback's arrival stop and "Start on the old node" check
    Portainer first; a lost create answer is not sent twice too soon.
  - The rollback blocks when the Portainer `DELETE` fails or the stack still runs on the new
    node; a recreate that created nothing touches nothing on the new node.
  - A final copy with unreadable files rolls back (`final_copy_incomplete`).
  - An admin-closed stop on the old node keeps its possible hold (`origin_stop_unknown`).
  - New action "Stop it again on {new node}" (`POST /migrations/{id}/arrival-stop`); "Start on
    the old node" refuses containers on the new node whose restart policy is not "no", and the
    migration stays
    `rollback_failed` until the start is healthy.
  - "Remove what was left" deletes the Portainer stack on the new node first.
  - The copy made before "back to the old node" is kept while the stack stays on the new node;
    it and the final copy of a confirmed migration then follow the normal retention rules.
  - The idle migration sweep reads only (no wait at SQLite's write gate; it did not remove the
    setup stalls, below); the rolled-back alert only when the stack runs again.
  - Not changed: the aux-address comparison (finding 12) already ignores older copies (Go test
    added).
- Manual page `docs/manual/migration.md`; acceptance matrix rows M1 and M4 updated.
- Test results after the fixes, one suite at a time, 4 workers, load average 6–13 from other
  work on the machine. Commits: `0955082` review fixes; `498259d`, `3a8e0d1`, `aa33401` test
  fixes; `37596d0` frame routing without the write gate (product); the last commit makes the
  "Start on the old node" gate stricter (targeted tests only, below).

  | Suite | Commit | Result | Wall time |
  | --- | --- | --- | --- |
  | py-lint | every commit | clean | 15 s |
  | py-test (SQLite) | `77426b2` | 1324 passed, 43 skipped | 18 min |
  | py-test-pg-prefixed | `77426b2`, then `498259d` | run 1: 1 failed (open, below); run 2: 1323 passed, 44 skipped | 22 + 19 min |
  | py-test-restic | `77426b2`, `3a8e0d1`, `aa33401`, `37596d0` | run 1: 1 failed, 1 error; run 2: 4 failed; run 3: 3 failed; run 4: **1361 passed, 7 skipped** | 26, 28, 28, 25 min |
  | go-lint, go-test | `aa33401` | clean; 19 packages ok | 12 s, 39 s |
  | go-it-restore | `aa33401` | 80 tests and 64 subtests passed | 2 min 44 s |
  | web-test | `aa33401` | 345 passed in 30 files (typecheck clean) | 1 min 20 s |
  | web-build | `aa33401` | built; the main chunk warning stays | 1 min 9 s |
  | images | `aa33401` | central and agent built (unique tags, removed) | 2 min 51 s |
  | e2e | `aa33401` | **passed** (M1–M8, migration part 477 s; 1609 answers, 7 logs, 22 alert deliveries clean) | 43 min |
  | e2e-ui | `aa33401` | passed | 6 min 28 s |

  py-test, the PostgreSQL suite, images, e2e and e2e-ui ran before `37596d0` and the last
  commit; those two were checked with `test_migration_safety.py`, `test_migration_flow.py`,
  `test_restores.py`, `test_backup.py`, `test_destinations_authz.py` on SQLite and
  `test_migration_safety.py` on PostgreSQL.

  - **Product bug found by the suites (fixed, `37596d0`):** every agent frame asks the backup,
    restore and migration services whether its operation is theirs (phase 2 added the
    migration's question first); each was a transaction queued at SQLite's write gate, and
    under load the gate's 5 s wait ran out and "database is locked" ended the agent's channel.
    The lookups now read in a deferred transaction (regression test fails without it). That an
    exception while routing a frame ended the whole channel is fixed too (22 Dec, below).
  - **The stall under load: fixed on branch `fix-stall`, merged here on 22 Dec** (reads queued at
    SQLite's write lock, work done on the event loop, heaps that grew from test to test; "Slowness
    under load", below). The setup waits of `aa33401` are back to 5 s. The slow-hashing check of
    `3a8e0d1`, back at 0.3 s, failed again (0.39 s; measured: only CPU time and waits for a CPU,
    no wait at the write lock), so it now checks the order of the steps and no seconds. The full
    suites have not run on the merge yet. What was seen on 16 Dec: the restic runs 1–3 each failed a
    different set of tests, nearly all waits running out (5 s setup waits for the definition
    reads, a 20 s restore pump) or a background sweep acting during a slow test, at load average
    9–13. The two py-test setup timeouts of the first pass are of the same kind: the idle
    migration sweep fix (finding 8) did **not** remove them (they came back in restic run 2,
    after it). The test-only changes (setup waits 5 s → 30 s, the secrets pump 20 s → 60 s, the
    slow-hashing bound 0.3 s → 0.5 s, the node monitor stopped in one alert test, two races with
    the backup sweep and the "accepted" frame) made the suites pass but hid this slowness.
  - **Open, not reproduced:** `test_stacks_api.py::test_requested_inventory_and_operation_states`
    on PostgreSQL (run 1): the requested inventory stayed `running` 5 s after its result, two
    `GET /operations` in those 5 s, and at teardown psycopg's "query cancellation interrupted
    (CancelledError)" (a query still waiting). Passed alone and in a 4-worker run of three
    modules. Same module and signature as the PostgreSQL stall of 15 Dec; the teardown warning
    suggests a database wait, not only a frozen loop.
  - **Fixed (22 Dec):** the unraisable `ResourceWarning` of restic run 1 (an unclosed subprocess
    transport, `returncode=-9`, both pipes still open). Two leaks, each reproduced by a test that
    fails on the old code: `Process.wait()` returns at the exit, not when the pipes close, and
    after a cancelled or timed out call nobody closed them; and asyncio's own clean-up of a
    process cancelled while it starts skips the pipes it has not connected yet
    (`subprocesses.py`). The first gives the warning seen; which call left it is not known.
- Open for phase 2 (after the merge of 22 Dec):
  - "Back to the old node" must bring back the data written on the new node (owner decision of
    17 Dec): not built, the stack goes back to the data it had at the switch. Migration without
    Portainer (17 Dec) is not built either.
  - An image pinned by digest is refused at the pre-copy (`BY_DIGEST`, with its own text): no
    check row before it.
  - The central waits 10 min for `stack.remove`, the agent may take 30.
  - The e2e-ui walk opens the migration pages with invented answers (no second engine); the new
    parts of `./dev e2e` and `./dev e2e-ui` have not run yet.
  - Many lookups of the migration service (`migration/service.py`) that only read still take
    SQLite's write lock for a moment; its GET routes, idle sweep and frame routing do not.
  - By decision, no remnant claim is opened on the new node after `rollback_failed` (owner
    question 47, default accepted).
- Closed by the web on branch `p2-open-web` (22 Dec): texts for `not_held`, `remove_failed` and
  every other code (`migration-codes.test.ts`); the walk of the migration pages; the secrets
  crawl of the migration routes (`test_migration_secrets.py`).
- Closed by the central on branch `p2-open-central` (22 Dec; `docs/dev/phase2-design.md`, "Open
  points closed by the central"; targeted tests only, full suites and e2e still to run): errors
  contained to one agent frame, with results and Resync handled again in the background; the
  orphan scan adopts the snapshots of `migration.copy` and `image.export` and no longer raises
  a false "unknown copy" during an export; operations of migrations final for 180 days are
  purged; `restore.stack.check` on the agent route; the migration's own reason texts for
  `stack_not_restarted`; pipes of a killed restic or rclone closed. Found on the way and fixed:
  a finished step whose record failed (busy database, restart) was run again or, for the stop
  on the old node, taken for "nothing changed" with the stack left stopped. The restore's step
  machine (stage 10, `restores/service.py` `_advance_once`) has the same window (seen by reading
  the code, not reproduced): open.
- Owner questions of phase 2: 1–42 in `docs/dev/phase2-design.md`, plus 52–53 from the central's
  open points (migration rows never expire; red `recreate` row) and 43–51 from the review
  (same file, "Owner questions"): incomplete final copy rolls back; the copy before a return is
  kept while the stack stays on the new node; the final copy after a confirmation counts as a
  manual copy; "Stop it again on the new node" without name or 2FA and not during a recovery
  hold; "Start on the old node" refused while a container on the new node has a restart policy
  other than "no" (no remnant claim); an admin-closed stop gives `rollback_failed`; Portainer still deploying gives
  `rollback_failed`; "Remove what was left" refused when Portainer does not delete; a failed
  Portainer delete or a stack still running blocks the rollback.
- Not merged into `main` and not pushed: the owner reviews phase 2 first.
- Agent open points (22 Dec, branch `p2-open-agent`; `docs/dev/phase2-agent-design.md`, "Open points
  closed"): image export and import pass between 28.0.4 (classic store) and 29.10.0 (containerd) in
  both directions (`./dev go-it-migration-cross`); a restart never undoes a relocate stop;
  `stack.remove` stays inside its stack; `restore.stack.check` goes on without the images. Not
  tried: a physical switch, a real host reboot, a node with a system containerd.

## Slowness under load (22 Dec, `fix-stall`)
The main causes of the waits that ran out on a loaded machine (the "open" stalls below) were
found; one failure stays unexplained (`test_cancel_before_the_portainer_create_wins`, below):

- **Tests kept old applications alive.** SQLAlchemy caches compiled statements on the mapped
  classes, and the PostgreSQL dialect its reflection queries, per engine; each test makes an
  engine. A worker grew to 1.6 million objects (SQLite) and 2.1 million (PostgreSQL), and one
  full garbage collection stopped the event loop for up to 8.5 s. Both caches are cleared after
  each test (`tests/conftest.py`); a worker stays below
  135,000 objects, besides about 300,000 (modules, collected tests) the collector now skips.
- **Reads queued at SQLite's write lock** (product). Every transaction took it, and the queue
  opened before the `COMMIT` had run. GET requests, lookups and the first look of the periodic
  checks now use `read_session`; the queue opens after the `COMMIT`. A session's last use is
  written at most once a minute.
- **Idle sweeps took the write lock** every few seconds, and Portainer matching before every
  definition read (product). They read first and write only when there is something to do. Three
  places were missed by the branch and fixed after it: the two alert checks of every minute
  (stacks on two nodes, operations without an outcome) and the look after each check of a plan.
- **File work on the event loop** (product): the time zone check read about 500 files at each
  call; the key files were synced there. Now read once at start, and written in a thread.

Review of the branch: a decision made on a read without the lock is checked again in the
transaction that writes, or was already a separate transaction; PostgreSQL never had that lock,
so its reads did not change. Two defects of the branch itself found and fixed: a master key write
cancelled twice left the file behind (the next try answered "already exists"), and the unlink of
a stack from Portainer no longer checked that the stack was still matched.

Full runs, 2 workers, 6 busy processes beside them and other work on the machine:

| | restic, before | restic, after | PostgreSQL, before | PostgreSQL, after |
| --- | --- | --- | --- | --- |
| Commit | 6b5f728 | d2e6f35 | 6b5f728 | d2e6f35 |
| Result | **8 failed**, 1317 passed, 7 skipped | 1335 passed, 7 skipped | **2 failed**, 1287 passed, 43 skipped | 1298 passed, 44 skipped |
| Duration | 58 min 54 s | 35 min 38 s | 39 min 8 s | 30 min 6 s |
| Mean load average | 23.7 | 20.6 | 20.3 | 17.0 |
| Longest full collection | 8.5 s | 2.0 s | 6.1 s | 1.5 s |
| Full collections over 1 s | 67 | 13 | 61 | 7 |
| Time waited to begin a transaction (SQLite) | 4568 s | 901 s | – | – |

- The load was a little lower in the runs after, and part of the gain on SQLite is not the
  product: `/tmp` of the test container is now in memory, so a commit no longer waits for the
  disk (1229 s of commits before, 61 s after). The product still syncs every commit. Open: no
  run after the fixes with `/tmp` on disk, so the product's own share is not measured.
- The 10 failures before were all waits that ran out. In the failing wait, 5 had a full
  collection of 3.3 to 7.1 s, 3 had only queues at the write lock (5.9 to 17 s in all) and short
  stops of the loop. `test_in_place_data_failure_restarts_the_stack` was the queue's own 5 s limit
  ("database is locked"). `test_cancel_before_the_portainer_create_wins` ran out too, but the
  measuring plugin failed at that point, so its cause is not recorded.
- An earlier pair of runs (178557b, load about 10) also passed: 1333 and 1296 tests.
- py-lint clean on d2e6f35. Not run: py-test without restic, web, Go, e2e.

Still open:
- The restore of an installation from the catalog rebuilds the database in one write transaction
  (6.9 s in one loaded run): three background checks gave up after 5 s with "database is locked",
  logged it and go on at their next turn. The test passed.
- Under this load the event loop still stops for up to 1.6 s (CPU shared by about 20 processes).
- A GET that writes answers 500 (`ReadOnlyTransactionError`): new GET routes must use
  `write_session` to record something.

## Merge of the review fixes (23 Dec, `p2-integration`)
One run on the merged tree, 2 workers, while other suites ran on the machine. No full suites.

| Target | Result |
| --- | --- |
| `go-lint`, `go-test` | passed |
| `py-lint` | passed; before, 4 lines too long, then 2 |
| `web-test` | 446 passed. First run after the merge: 3 failed (alert catalog not regenerated, two codes without a text). One early run overlapped `py-lint` and a unit test file |
| Python: `test_migration_*`, `test_alerts_api`, `test_alerts_service`, `test_restore_integration`, `test_restores` | 269 passed, 2 failed, 4 skipped in 28 min. Both failures were one cause: an alert text (`central_restarted`) for a reason the central never sends. Text removed; the three files with alert tests then gave 84 passed, 2 skipped, and `web-test` (446) and `py-lint` passed again. The 40 s limit in `test_migration_safety.py` was not hit |
| After the F47 fix: `test_restore_integration`, `test_alerts_*`, `test_migration_review`, `_secrets`, `_defects` | 124 passed, 3 skipped; `web-test` 446 and `py-lint` passed. The other `test_migration_*` files were not run again |

## Merged `main` (22 Dec, 8b09298)
- py-lint and go-test clean, web-test 289 passed (`mrg-web-test.log`, this tree; the last run on
  the branch had 288 passed and 1 failed, below); the generated files (notices, `codes.json`,
  alert catalog) are up to date. Not run on the merged tree: the full Python suites, images, e2e,
  e2e-ui.
- The touched Python test files, with the secrets and inventory files (real restic, 2 workers,
  load 6–10): 281 passed, 2 skipped, 2 failed.
  - `test_db_engine.py::test_connection_of_a_cancelled_open_is_closed`: a race of the test's own
    timers (a 0.2 s stop of the loop fails it every time, and the connection is closed one loop turn
    later). Now driven by events; the file passes.
  - **Open, cause not proven:** in
    `test_restores.py::test_lost_portainer_create_waits_before_the_arrival_stop` the first
    definition read did not arrive within 5 s; nothing measured that run. With the stall probe the
    test then passed 4 of 4 on `main` (that wait: about 1 s). In turns with `fix-stall`
    it cost the same (28–38 s on `main`, 29–35 s on `fix-stall`), so the merge did not make it
    slower. Limit unchanged; `test_restores.py` had no fully green run on the merged tree then.
  - Same investigation: on the `fix-remnant` branch (22 Dec, 2 workers), 1 failed, 132 passed, 2
    skipped: `test_restores.py::test_name_conflict_after_a_lost_create_adopts_the_stack`, which
    passed alone. Cause not recorded. Both tests lose the answer of a Portainer create.

## Final test results (23 Dec)
One suite at a time on `main` 750da7d, 2 workers for the Python suites. 80fa3b5 on top of it
changes one web test only.

| Suite | Result | Wall time |
| --- | --- | --- |
| py-lint, go-lint, go-test | clean, passed | under 1 min |
| py-test-restic (every Python test, SQLite, real restic) | 1424 passed, 8 skipped | 28 min 38 s |
| PostgreSQL, the three restore test files | 123 passed | 11 min 2 s |
| web-test | 288 passed, 1 failed (below); 289 passed on 80fa3b5 | 1 min 59 s |
| web-build, images | built locally (not published) | 1 min 48 s |
| e2e | passed | 35 min 44 s |
| e2e-ui | passed (every route in English and Italian) | 4 min 20 s |
| go-it-restore | passed; `recreate with Compose` skipped (needs `FW_IT_COMPOSE`), e2e P13 covers it | 2 min 28 s |

- The web failure was an outdated test: `maintenance.test.ts` expected a lower-case reason, the
  page capitalises it on purpose.
- Before the last two merges, on c5f8cc8: py-test (SQLite) 1350 passed, 43 skipped; PostgreSQL in
  full 1349 passed, 44 skipped. After them only the restore files ran again on PostgreSQL.
- `test_lost_portainer_create_waits_before_the_arrival_stop` (22 Dec, above) passed in all of
  these runs. The same symptom (a definition read not delivered within 5 s) came once on the phase
  2 branch and was then measured (23 Dec, about 700 starts): normally 0.2–0.5 s; with the machine
  busy with other work once over 5 s, the central progressing all the time and no frame lost. Not
  the disk flush of SQLite: without it the waits were as long. The helper `tests/agents.py::recv`
  took a slow central for a lost frame; now it fails when nothing came **and** the dispatcher has
  nothing left to do (`test_agents_recv.py`). That the failure of 22 Dec had this cause is likely,
  not proven.
- Not run: arm64 images, `py-test-data`, `go-it`, `go-integration-backup`, `go-test-race`, the
  2.39 Portainer line on this tree (passed on 16 Dec), a real power cut during a restore step.

## Final test results (16 Dec)
Full runs on `main` (a9e0190, then fdc2349 for the e2e and web runs), one suite at a time, 4
workers for the Python suites. Load average 8–12 during the Python runs (other work on the
machine).

| Suite | Result | Wall time |
| --- | --- | --- |
| py-lint | clean | 9 s |
| py-test (SQLite) | 1285 passed, 42 skipped | 12 min 7 s |
| py-test-pg-prefixed | 1284 passed, 43 skipped | 15 min 52 s |
| py-test-restic | 1319 passed, 7 skipped, **1 failed** (below) | 18 min 7 s |
| go-lint, go-test | not run: no Go change since the last push | |
| web-test | 268 passed in 26 files (typecheck clean) | 2 min 21 s |
| web-build | built; the 990 kB main chunk warning stays | 1 min 12 s |
| images | central and agent built locally (not pushed) | 2 min 48 s |
| e2e-ui | passed (every route in English and Italian) | 5 min 2 s |

- **Fixed (product):** `test_restores.py::test_start_anyway_waits_for_portainer_after_an_unknown_deployment`
  (no definition read within 5 s) and a SQLite "database is locked" in
  `test_name_conflict_after_a_lost_create_never_listed[False]`, both under load. Cause: every
  transaction starts with `BEGIN IMMEDIATE`, and SQLite's busy handler does not queue waiters,
  so tasks that start their next transaction right after committing could keep another one out
  for the whole 5 s timeout (seen in the debug log: waiters stuck while 20 to 38 other
  transactions completed). `db/engine.py` now queues the transactions of one engine in order on
  an in-process lock before `BEGIN IMMEDIATE`; regression test
  `test_db_engine.py::test_a_waiting_transaction_is_not_starved` fails without the fix. The first
  failure was not reproduced; its cause is inferred from the second. Refused or unsent definition
  reads are now logged at INFO. Full `py-test-restic` after the fix: 1325 passed, 0 failed.
- **Fixed (test only):** `test_restores.py::test_admin_closed_origin_stop_leaves_start_anyway`
  failed once in a stressed parallel run: the test marked the stop child unknown before the
  agent's "accepted" frame was handled, which then revived it (by design) and the close was
  refused `not_unknown`. The test now waits for the child to run first (fdc2349).

## Final test results (15 Dec)
Full runs on 34fbf19 in separate worktrees, one suite at a time; `main` then took the
`fin-suite-py` fixes (merge ff1155e, same tree as `fin-suite-py` 0f9f9bb).

| Suite | Result |
| --- | --- |
| py-lint | clean (34fbf19, again on 0f9f9bb and on merged `main`) |
| py-test (SQLite) | 1270 passed, 41 skipped (34fbf19) |
| py-test-pg | first run 3 failed (below); rerun on 7cdb07b: 1269 passed, 42 skipped, 0 failed |
| py-test-restic | first run stopped at about 55% by a usage limit, 2 failed (below); rerun on 7cdb07b: 1304 passed, 7 skipped, 0 failed |
| not run in this pass | `py-test-pg-restic`, `py-test-data`, `go-it`, `go-integration-backup`, `go-test-race`, P14 (`py-test-restic -m slow`) |
| go-lint | clean (34fbf19) |
| go-test | 293 passed (34fbf19) |
| go-it-restore | 78 tests and 142 subtests passed; once more with `FW_IT_COMPOSE` set: 143 subtests, `recreate_with_Compose` included (34fbf19) |
| web-test | 263 passed in 26 files (34fbf19) |
| web-build | built; one warning: the main chunk is 990 kB (over Vite's 500 kB) |
| images, e2e | images built; full `./dev e2e` passed (33 min): P3–P13 (P13 with and without Portainer), SFTP, P15, P16, P17 stores and deliveries (34fbf19) |
| e2e-ui | passed: the browser test with every route in English and Italian (P18 walk) (34fbf19) |
| parallel runs (15 Dec, branch `t15-pyfast`, 4 workers, load average 5–7) | py-test on e512f35: 1269 passed, 41 skipped, 1 failed and 1 error (11 min 26 s; the error was the subprocess leak; the failure is open, above); on 60c0577: py-test-pg-prefixed 1272 passed, 42 skipped (12 min 33 s); py-test-restic 1307 passed, 7 skipped (15 min 35 s); py-test-data 4 passed (1 min) |
| merged `main` | py-lint clean; `test_backup.py`, `test_destination_change.py`, `test_maintenance_restic.py` with real restic: 91 passed, 1 skipped (13 min) |

Failures in the first runs:
- Fixed (test only): `test_backup.py::test_unexpected_metadata_error_is_a_failed_attempt` (the
  startup metadata round ran inside the test; 17c6ad7); `test_destination_change.py::test_refusals`
  (expected the target row a refused move now removes; 7cdb07b);
  `test_maintenance_restic.py::test_stale_lock_is_removed_and_the_command_retried` (killed restic
  before it renamed its temporary lock file: 4 of 20 runs, then 15 of 15 passed; 0f9f9bb).
- **Fixed (product):** `test_backup.py::test_running_entry_in_resync_and_pending_cancel` on
  PostgreSQL (a psycopg `AsyncConnection` garbage-collected while open). Cause: during shutdown
  the backup sweep loop is cancelled after `BackupService.close()`, so a sweep in that window
  could spawn a metadata round that outlived the engine; its connection went back to the disposed
  pool and was never closed. Observed under CPU stress (2 of 24 runs). `BackupService.spawn` and
  `Dispatcher.spawn` now start nothing once `close()` has begun; regression test
  `test_lifespan.py::test_sweep_after_backup_close_starts_nothing` fails without the fix (6571c05).
- **Fixed (test only):** `test_backup.py::test_definition_only_copy` (SQLite, after the merge):
  it waited for the copy to turn ok, but the operation's metadata and close steps are set right
  after in their own transaction; it now waits for the close step too, as the data-copy test
  already did.
- **Probably explained, not reproduced** (22 Dec, above: full collections of up to 6 s on PostgreSQL):
  `test_stacks_api.py::test_moved_definition_and_failed_helper_keep_files` on
  PostgreSQL: `wait_operation` timed out after 5 s with a single `GET /operations/...` in the log.
  Investigated about 55 min: only a freeze of the whole event-loop thread (GIL held, GC pause, or
  the process not scheduled) reproduces the signature; no lock, missed wake-up, connection or DNS
  wait in the code path (pg_locks and pg_stat_activity clean over about 60 instrumented runs).
  Not reproduced. Probe (15 Dec, `FW_TEST_GC_PROBE`, parallel runs with 4 workers, load
  average 5–9, wall-clock times): the heap of each worker process grows during the run (0.25 to
  1.27 million objects; not in step with the number of tests) and full collections late in a
  worker took 1–2 s, at most 3.4 s (PostgreSQL run); 35–39 tests per suite had one over 1 s.
  What each test left alive was found on 22 Dec.
- **Probably the same causes** (22 Dec, above), not reproduced:
  `test_backup.py::test_orphan_scan_after_purge` (parallel SQLite run, 15 Dec): the
  second agent session waited 5 s for the backup frame; the backup was accepted (202) but its
  log has no "sent to node" line. A 1.39 s full collection happened in that test. 12 runs
  alone under CPU stress passed.

## Overnight plan (10–11 Dec)
- Wave A (parallel, separate worktrees): stage 5 destinations + data path; stage 7 alerts
  (web, Telegram, webhook, heartbeat ping); recovery tool end to end.
- Wave B: stage 6 backup (needs 5).
- Wave C (parallel): stage 8 schedules, stage 9 retention + integrity, stage 10 restore,
  stage 11 catalog copy + recovery; one integrator merges them in order (migration chain).
- Wave D: stage 12 closing (leak test, i18n audit, headers, full e2e, docs, local images).
- Prepared on branch `prep-stage5`: stage 5/6 designs and tool checks, retention and schedule modules.
- Owner questions collected locally, work continues with the stated defaults.
- 11 Dec: stages 5, 6, 10 (agent) and 11 integrated on `main`; stage 7 waits on its track.

## The repository is public (28 Dec)
- Public since 28 Dec; private vulnerability reporting on, social preview uploaded. The whole
  history was searched for private names, addresses and common key formats: only fake test keys.
- `ci` was red on `main` from 23 Dec. Two causes, both in the tests: the fake agent still listed as
  running a stack it had stopped, so the central stopped it again; the agent's journal waited for a
  busy disk inside the 2 s a backup test gives (`./dev go-test` now has `/tmp` in memory).
- Suites on the fix: Python 1399, with restic 1434, web 334, Go all passed. PostgreSQL and the
  end-to-end tests not run again: no product code changed.

## Images and version 0.1.0 (28 Dec)
- Owner decision of 28 Dec: the first version is 0.1.0, without the migration (planned for 0.2.0).
- `.github/workflows/images.yml` publishes both images when a version tag is pushed, only if `ci`
  is green on `main` for that commit (`docs/dev/publishing-images.md`).
- Published on 28 Dec (`v0.1.0` on `f6bc2a6`), amd64 and arm64, readable by anyone. The amd64
  central was pulled without an account and is healthy.
- Tried here for amd64: build, central healthy, version and agent image as expected; 104 tests
  around the change passed. Not tried: running the arm64 images
  beyond the start check of the central in the workflow.

## Next steps
1. First instance on a real host, with images built locally: the host is the owner's choice.
   For phase 2: full suites and e2e on `p2-integration`, once, at the end.
2. `destination_almost_full` and `agent_outdated` alerts: defined in `alerts.py`, no caller
   yet; `master_key_check_due` not built. Acceptance gaps:
   P17 Python-suite items (write-route crawl, migration flow, Portainer routes, destination
   change flow, per-stage allow lists); P18 raw-text and pseudo-locale
   checks (`docs/dev/acceptance-matrix.md`); `./dev acceptance` and `[Pn]` tags.
3. Agent-written definition in the backup (stage 10 design point 48), and the safety copy's
   downtime-estimate warning (needs size reads).
4. Restore wizard fields for the SMB, SFTP, FTP and S3 kinds: out of v0 by owner decision of
   11 Dec (folder form only; other kinds mounted on the central).
5. Stage 12 closing: before a release, the suites not run in the pass of 23 Dec (above) and the
   e2e scenarios on the final images.

## Code review: web, then unused code (`review-cleanup`, 23 Dec)
The whole web app was read. The main defects have a test that failed on the old code; the ones
fixed without a test are listed last. Main fixes:
- Stack settings: a typed downtime limit or health time was put back to the saved value at every
  refresh (5 s). The Backups tab and the Destinations page kept an unattended session signed in.
- Retention: a stack with its own rules opened as "installation default", so Save removed them.
- Destinations: a refused save emptied the form and hid the reason; the new host key of an SFTP
  server installed again can be accepted (the manual already promised it); a repository that is
  missing, unreachable or with another password was shown as ready.
- Restore: the wizard locks the items during the checks, shows refusals, notices checks older than
  30 minutes and asks again for warnings after new checks; the restore page can forget what was
  left on the original node and close a node operation whose outcome is unknown.
- Activity keeps rows pushed off the first page; refused cancel or delete of a round is visible;
  sizes use one unit (decimal) on every page.
- Without a test of their own: preview and definition answers out of order, double clicks on
  repository maintenance, old messages cleared, seconds of a destination test, rounds of a stack
  read again after an error, a refused default retention shown in its dialog, the reason why a
  node cannot be chosen for a restore.
Removed: 22 names of the central nothing uses, 25 texts nothing shows, duplicated web helpers.
Kept on purpose: the alerts planned below, the table reserved for OIDC, `GET /schedule-runs`.

| Suite (branch, 23 Dec) | Result |
| --- | --- |
| py-lint, go-lint, go-test, web-build | clean, passed |
| web-test | 319 passed |
| py-test (SQLite) | 1388 passed, 43 skipped |
| PostgreSQL, every test | 1387 passed, 44 skipped |
| e2e-ui | passed (every route in English and Italian) |

Not run: py-test-restic, e2e, go-it-restore (no change to what they cover except removed helpers).
Not reviewed line by line: the central and the agent, searched for unused code only.
Open: the last error of a Portainer instance is shown in English in the Italian pages. The phase 2
branches have the same web defects until `main` is merged into them.

## Interrupted restore steps (`v0-restore-step`, 22 Dec)
An error or a central restart at the end or the beginning of a step no longer repeats it, forgets
it, skips a volume, loses the safety copy or leaves the stack stopped with no alert. 23 tests in
`test_restore_steps.py`; the cases that were defects failed on the old code. Not tried with a real
process kill. Open: a step whose result can never be stored is tried again every 2 s with no alert.

## P17/P18 closing (`v0-p17p18`, 16 and 22 Dec)
- P17 e2e (S11, `tests/e2e/sweep.py`): inspects of service containers (polled while they
  live) and agents, agent state volumes (journal entries and log spools included), SFTP
  repository metadata, GET crawl as admin and observer; definition canaries in both stacks the
  P13 restores move (arrival checked); browser DOM, field values and storages after the wizards
  and dialogs of the browser test. No leak found.
- P18: `./dev ui-codes` → `web/src/i18n/codes.json` (70 namespaces, 757 codes, every API error
  code included) from the central's and the agent's source, checked code by code against both
  catalogs; Italian-equal-to-English check with an allow list. Texts written for the codes
  without one: operation failure reasons, restore refusals, backup warnings, the node's refusals
  in the restore checks, service, repository, Portainer and catalog copy errors, ping
  `http_<status>`.
- Vitest per-test budget raised from 5 s to 15 s: two tests (2–3.3 s alone) went over 5 s on
  the shared machine at load 15–19.
- Full `./dev e2e` runs: 16 Dec, first failed at the crawl (a bug of the crawl, fixed), second
  failed at the revocation check (over 2 s: the revoke request alone took over 3 s on the
  loaded machine; budget unchanged, the check now reports the two times), third cut at P13 when
  the work stopped. 22 Dec: passed on 5f7b566 (43 min; 57 GET routes, 86 service containers,
  108 state files, 1502 answers).
- 22 Dec, same commit: `./dev e2e-ui` passed; `test_ui_codes.py` and `test_alerts_service.py`
  52 passed; py-lint clean. The full Python suites were not run.
- web-test, 22 Dec, two runs on the same `web/` tree: 289 passed; later, at load 28 on 6 CPUs
  (a stall test of another branch keeps every CPU busy), 288 passed and 1 failed: alerts
  "keeps older pages when the list refreshes in the background" went over the 15 s budget.
  Alone at load 27 it passed in 5.3 s, 3.2 s of it CPU, spent rendering the 50 and 80 alert
  cards: no step waits on anything, the time is CPU it did not get. Budget not widened again.
  Open: the test's own cost (3.2 s of CPU), so it can miss the budget again under such load.

## Owner questions (defaults adopted, 14–22 Dec)
Questions 1–3 of 15 Dec are decided (owner decisions of 15 Dec): the inherited in-place
restore leaves the stack stopped; "Delete these copies" deletes the copies kept on an old
destination; an emptied destination takes its copy history with it.

New (16 Dec):
1. "Delete these copies" on an old repository marked to verify (a check found errors, or a
   copy was missing): the prune is skipped, so the space waits for a later check that passes.
   Default: not forced (the step says so, `old_copies_space_after_check`). Alternative: force
   the prune when no live copy and no unknown snapshot is left there.
2. "Delete these copies" on a disabled or failing old destination: the API refuses it before
   the step-up code is spent (and the job checks again before rclone or restic), pointing to
   "Remove from catalog" (a failing one is disabled first). Default: refused.
   Alternative: run it anyway.
3. Italian interface: technical terms kept in English (Backup, Log, Repository, Container,
   Database, Stack, Server, Host, Bucket, Password, "Web app", "Prune" as the name of
   restic's command). Default: kept (listed in `i18n-untranslated.test.ts`). Alternative:
   Italian words for some (for example "App web", "Pulizia definitiva").

New (22 Dec):
9. The last use of a web session is written at most once a minute, so the 30-minute idle end can
   come up to a minute early, never late. Default: accepted.
10. A moved stack that runs again on the old node while the central is unreachable: the central
    stops it at the reconnection. Default: the agent does not stop it by itself.
11. After a failed or interrupted stop on the old node, the next try comes after 1 h, with the
    critical alert open. Default: kept at 1 h.
12. `stack_running_on_two_nodes` is a critical event the specification's table does not have.
    Default: added.
13. Disabling a destination no longer checks its saved settings again, so one whose settings are no
    longer valid can still be disabled and removed. Default: accepted (edits and re-enabling check).
14. A stack removed from the node it left and created again there under the same name (`compose
    down`, then `up`) counts as a new stack: no alert that it runs on two nodes. Default proposed:
    a critical alert, no automatic stop (it may be wanted). Not built.
15. The Go libraries inside restic, rclone and Docker Compose: declared as not listed. Default: add
    the list and the licence texts before publishing the images.
16. An operation the node refuses as busy for 30 minutes (a stop on the old node, the checks of a
    restore plan, "start anyway") fails with `node_busy`. Default: 30 minutes, the limit already
    used for the node's lock.

Still open from 14–15 Dec:
4. A `missing` copy row, and an unknown snapshot still listed even if acknowledged, block the
   delete of its destination. Default: they block.
5. During a move rclone gets one CA list for both sides (both CAs, or one CA plus the system
   bundle). Default: accept.
6. A move's clean-up may overlap a backup round; a move while a backup bound to the old
   repository is pending is refused (`backup_in_progress`). Default: accept both.
7. Deleting a destination or a "keep" change while the recovery hold is set: allowed (catalog
   only, no file touched). Default: allowed.
8. The decA and decC questions stand as adopted (containerd subtree protected on restore, no
   restore of a definition-only copy on the same node, newest copy with data always kept,
   decC 1–13).

## Before version 0 (repo goes public)
- Third-party notices built (16 Dec, `v0-notices`): `THIRD-PARTY-NOTICES.md`
  generated by `./dev notices` from the lock files, stale check in `./dev test`; licence texts
  of restic, rclone, Compose (`deploy/licenses/`), of the npm packages and of the Go modules
  inside both images (`/usr/share/doc/ferryway/`). Libraries
  inside restic, rclone, Compose and the `psycopg-binary`, `cryptography` and
  `argon2-cffi-bindings` wheels listed with their texts in both images (22 Dec,
  `v0-bundled-licences`; `./dev notices-collect` after a version bump). Open, declared in the
  notices: texts of the Rust crates in `cryptography` and `pydantic-core` (their SBOMs name them)
  and of the code bundled in CPython (Expat, libmpdec, HACL*); pip is only pointed to.
- README, `docs/` (architecture, security, recovery), user manual, installation guide. Written
  stage by stage, final pass in stage 12.
- Landing-page content and graphics brief: local only, never pushed.

## Open points
- Message format: Protocol Buffers (spec proposal) adopted.
- Docker Engine 28 as minimum: the node engines of the e2e harness are 28.0.4 (`tests/e2e/README.md`),
  and the agent's phase 2 integration tests run on 28.0.4 and 29.10.0; no 28 node outside
  Docker-in-Docker yet.
- Apprise: not assigned to any phase.
- C7 (macvlan) tested on one host only.
- SECURITY.md: response time and supported versions to define before the first release.
- Client IP behind the user's reverse proxy: `FERRYWAY_TRUSTED_PROXIES` must be set at deploy.
- PostgreSQL: no automatic copy before schema migrations yet (only a warning).
- Central-wide sign-in cap (300 per 15 min) set by the stage 2 fixer: may need an owner decision.
- A restored central writes and prunes catalog copies on the real destinations at once (stage 11
  open question 3, default: no pause); to be confirmed.
- Repository lock: one mechanism in two layers since the stage 9 integration (stage 9 design,
  integration item 6); catalog repositories use the copier's per-target lock.
- The central never sends `repository_unreachable_grace_s`: the agent's 5-minute default
  applies (a node cut off from the central is bounded by min(5 min, downtime limit)).
- `./dev py-test`: intermittent "unclosed database" ResourceWarning in
  `test_nodes.py::test_pending_certificate_activated_on_connect` (also on the pre-integration
  `main`: 1 run of 4), and an occasional stall at the teardown of a `test_nodes.py` test (1 of
  3 targeted runs and 1 of 2 full runs on 12 Dec; a stall was also seen on 11 Dec): the
  thread dump shows the test client's event loop cancelling its last tasks without end. Cause
  not established; stage 7's monitor and alert worker now stop between runs.
- Stage 10 integrator notes still open: 0 (stop/start operations), 2 (restore results in the
  journal; accepted ids are now kept on disk), 5 (log lines), 6 (shared health rule), 10
  (agent-written definition).
- A stack with nothing to copy gets a definition-only copy (owner decision of 11 Dec; stage 6
  design item 31); it restores as a whole stack only. Retention always keeps the newest copy
  with data (`last_with_data`), and an in-place restore whose safety copy would hold no data
  shows the red `safety_copy_impossible` check (the user may skip the safety copy).
- A restore never writes into containerd's data directory nor below it (read-write); a bind
  there is restored into a new volume (stage 10 design point 19).
- Recovery hold (owner decision of 11 Dec) done: a central rebuilt from the catalog keeps
  rounds, backups, forget/prune, checks and catalog copies suspended until an administrator confirms
  that the old central is off (stage 11 design, Resolved 22; `Runtime.recovery_hold`). Work
  open in the restored catalog is not resumed while held: queued backups end skipped, open
  restores end failed with no step on the nodes, remnants are alerted but not stopped, the
  metadata retry and orphan scan wait.
- Destination change of a stack with copies (owner decision of 11 Dec) done: move (restic copy,
  read-back, switch, removal of the old copies) or keep, chosen every time
  (`docs/dev/destination-change-design.md`). A change open in the restored catalog ends failed
  `recovery_hold` with no restic command, and no move starts while held. An emptied destination
  can be deleted, its repository rows with it. Open: copy and verify speeds on remote
  destinations not measured; the one-sided CA list was not run against a TLS destination with
  rclone 1.76.1.
- Test suites (15 Dec): the PostgreSQL unclosed `AsyncConnection` (fixed) and the 5 s stall in
  `test_stacks_api.py` ("Slowness under load"). Likely fixed (15 Dec): a subprocess
  garbage-collected while running (seen in `test_destinations_api.py` and in the first parallel
  run, the leaking test not identified): a cancelled restic call left restic running and a
  cancelled `rclone.run` did not wait for rclone; the same warnings come from both without the
  fix, and the later PostgreSQL and restic runs had none;
  `./dev go-it-restore` skips the Compose recreate check unless `FW_IT_COMPOSE` is set.
- Web: one 990 kB JavaScript chunk (code splitting later); npm warns that the indirect
  dependency `glob@13.0.7` is deprecated.
- `./dev py-test` (16 Dec, branch `v0-notices`, 2 workers, host load 10–12): one failure of
  `test_backup.py::test_reused_snapshot_id_is_not_recorded`: the second manual backup was
  accepted (202) but not sent to the fake agent within the 5 s frame timeout (no "sent to
  node" line). Not reproduced: alone 3 of 3 passed, `test_backup.py` with 2 workers passed.
  Cause not established (no lost wake-up found in the dispatch path).
- Alert events without a row in the specification: `catalog_copy_failed` and
  `recovery_hold` (severity high by default); destination down, repository missing and password mismatch only surface as
  `backup_failed` / `catalog_copy_failed` (owner questions).
