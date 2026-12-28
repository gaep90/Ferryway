# Phase 2 checks – Portainer's migrate, associate and backup calls

Real runs behind `docs/dev/phase2-portainer-design.md`, on Portainer CE 2.45.5 and 2.39.9 (server
and Portainer Agent of the same version). Node a is Engine 28.0.4, node b Engine 29.10.0, both
privileged Docker-in-Docker containers with a Portainer Agent, as in `tests/e2e/fwportainer.py`.

Everything is invented and thrown away. Objects on the host are named `p2-portainer-api-<version>-*`
(set `P2_PREFIX` to change it), and only those are removed. Portainer is published on a random
port of 127.0.0.1. Passwords, keys, tokens, webhook ids and environment values are masked in the
logs; of a backup archive only file names, sizes and yes/no answers are printed.

```sh
./run-all.sh                      # both versions, logs in out/ (over an hour on a busy machine)
PARTS=backup ./run-all.sh         # one part
python3 migrate.py 2.45.5 s1 a1   # some scenarios
```

| Script | Scenarios |
| --- | --- |
| `migrate.py` | S1–S9 `POST /stacks/{id}/migrate`: running, held, stopped, failed deploy, silent source agent, lost answer, Git and uploaded files, name taken; S8 a webhook on a held stack; A1–A4 `associate` + `start` and its rollback; M1 migrate at the confirmation |
| `sequences.py` | B1 a text stack with the old agent off; B2 Git updates suspended and put back, with a login; B3 the Git poll, each step with a control; B4 several files and `env_file`; B5 `DELETE` after a move; M2, M3 migrate at the confirmation failing, and the way back; M4 unknown environment; M5 the whole sequence on a Git stack; M6 what must be on the target |
| `backup.py` | K1 contents, K2 rights, K3 load, K4 during a deployment, K5 restore, K6 into the other version |
| `reads.py` | reads with a valid key while a backup runs |
| `rapid.py` | backups one right after the other: is every archive whole? |
| `open_archive.py` | the central's own check of an encrypted archive (needs `cryptography`, run by hand) |
| `lab.py`, `gitserver.sh`, `gitserver2.py` | the lab; a small Git server, with and without login |

A PASS line states what the design relies on; lines that start with HAZARD pass when the dangerous
behaviour is there. The findings are in the design document.

## Results (22 Dec 2026)

| Log in `out/` | 2.45.5 | 2.39.9 |
| --- | --- | --- |
| `migrate-*` | 62 PASS, 0 FAIL | 60 PASS, 1 FAIL (A3, see below; `migrate-2.39.9-a3.log` after the correction: 3 PASS) |
| `sequences-*` | 63 PASS, 0 FAIL | 61 PASS, 0 FAIL |
| `backup-*` | 15 PASS, 0 FAIL | 15 PASS, 0 FAIL |
| `reads-*`, failed reads during backups | 0 | 18 |
| `rapid-*`, archives without the database, of 40 | 3 | 0 |
| `open-archive-*` | 3 PASS | 3 PASS |

## Corrected on the way

Checks that failed at first, and why. None was rerun without a change to the cause.

- **S7, S8, A1 (first run):** Portainer could not clone from the lab's Git server (Git's
  `safe.directory` for the CGI user). Fixed in `gitserver.sh`.
- **S8 (second run):** the webhook did not start the held stack. Portainer's Git redeploy always
  pulls, and the test image was in no registry. The Git stacks now use a public image.
- **Git poll (second run, 2.45.5):** no start in 100 s. Since 2.44 the interval belongs to the Git
  source, not to the stack, so nothing was polling. The check moved to B3, on its own repository,
  with a control that the poll works.
- **A3 (2.39.9):** the check expected 2.45's error state. 2.39 leaves the record inactive after a
  failed start, so a new start works once the leftovers are gone. The check now says so per
  version (`out/migrate-2.39.9-a3.log`; the FAIL in `out/migrate-2.39.9.log` is this one).
- **K3 (first run, 2.39.9):** some reads with a valid key got 401 during a
  backup. Not chance: 2.39 closes its database for the copy (`api/datastore/backup.go`), 2.45 copies
  it open. `reads.py` shows it with a control; K3 now expects it on 2.39.
- **K1, K5 (first run, 2.45.5):** wrong expectations. An empty `/data/backup` folder stays (no file
  in it); an initialised instance checks the setup token first (403) and refuses with 400 when it
  is given; after a restore Portainer reloads by itself and its container does not stop.
- **K5, K6 (second run, 2.45.5):** the restored Portainer did not know the old API key. The archive
  had no database: the script had asked for two backups within one second. A defect of Portainer,
  shown with a control by `rapid.py`; the scripts now leave 1.2 s between backups.
- **B3 alone (2.45.5):** Portainer could not reach the Git server, which was marked ready before it
  listened. The scripts now wait for its answer.
