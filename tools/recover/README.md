# ferryway-recover

Offline tool: derives restic passwords from the master key, so a backup (or the central's
catalog copy) can be opened with plain restic when the central is gone. It needs neither the
central nor network access. The full procedure, from the catalog to one restored volume, is in
[the user manual, "Catalog copy and recovery"](../../docs/manual/recovery.md).

Key format and derivation follow `docs/dev/stage2-design.md` (section "Keys"); the shared test
vectors are in `testdata/key-derivation-vectors.json`.

## Build

Standard library only. With Docker (from the repository root):

```sh
docker run --rm -u "$(id -u):$(id -g)" -e HOME=/tmp -e CGO_ENABLED=0 \
  -v "$PWD":/src -w /src/tools/recover golang:1.27-alpine \
  go build -trimpath -o ferryway-recover ./cmd/ferryway-recover
```

With a local Go toolchain: `cd tools/recover && go build ./cmd/ferryway-recover`.

## Usage

```sh
ferryway-recover repo-password --repository <repository-uuid> < master.key
ferryway-recover catalog-password < master.key
ferryway-recover portainer-backup-password --instance <instance-uuid> < master.key
```

- `repo-password`: the password of a stack repository (folder `repos/<repository-uuid>` under the
  Ferryway folder of a destination).
- `catalog-password`: the password of the catalog repository (folder `catalog`), which holds the
  encrypted copies of the central's database (HKDF label `ferryway/v1/catalog`, base64url).
- `portainer-backup-password`: the password of the configuration archives of a Portainer instance
  (HKDF label `ferryway/v1/portainer-backup/<instance-uuid>`, base64url), which Portainer asks for
  when an archive is restored. The restic repository that holds them is `portainer/<instance-uuid>`
  and opens with `repo-password --repository <instance-uuid>`.

- The master key is read from **standard input only**: a file (such as the central's
  `master.key`) or a pipe. It is never taken from the command line (process list, shell
  history) and the tool refuses a terminal on standard input, because typed text would be
  echoed. Case, spaces, line breaks and dashes are ignored, so a key retyped from the printed
  copy works as long as it is the 52 base32 characters.
- `--repository` is the repository UUID (`01890a5d-ac96-774b-bcce-b302099a8057` form, any case).
- Output: the password followed by a newline on standard output, nothing else. Errors go to
  standard error and never contain the key. Exit code 0 on success, 1 on a bad key or read
  error, 2 on a usage error.

To type the key by hand without echoing it, read it into a shell variable first (bash; `printf` is a
builtin, so the key does not reach any process argument list):

```sh
read -rs FERRYWAY_KEY            # type or paste the key, then Enter (nothing is shown)
printf '%s\n' "$FERRYWAY_KEY" | ferryway-recover repo-password --repository <uuid>
unset FERRYWAY_KEY
```

## Opening a repository with restic

restic takes the password from `--password-file` / `RESTIC_PASSWORD_FILE`, from
`--password-command` / `RESTIC_PASSWORD_COMMAND`, from `RESTIC_PASSWORD`, or otherwise asks
for it interactively ("enter password for repository:"). Sources:
<https://restic.readthedocs.io/en/stable/030_preparing_a_new_repo.html>,
<https://restic.readthedocs.io/en/stable/075_scripting.html#environment-variables> and
<https://restic.readthedocs.io/en/stable/manual_rest.html> (global flags). restic trims
surrounding white space from the password file and from the command output, so the trailing
newline printed by this tool is harmless (restic source, `internal/global/global.go`).
`example.test` below stands for your destination.

**Password command (nothing written to disk).** restic splits the command string itself (no
shell) and gives the command no standard input, so wrap it in `sh -c` for the redirection:

```sh
restic -r sftp:backup@example.test:/srv/ferryway/<repo> \
  --password-command "sh -c 'ferryway-recover repo-password --repository <uuid> < /secure/master.key'" \
  snapshots
```

**Password file.** Write it with restrictive permissions and delete it afterwards:

```sh
umask 077
ferryway-recover repo-password --repository <uuid> < /secure/master.key > /secure/repo.pass
export RESTIC_PASSWORD_FILE=/secure/repo.pass
restic -r sftp:backup@example.test:/srv/ferryway/<repo> snapshots
rm /secure/repo.pass
```

**Interactive prompt.** Run `ferryway-recover` as above, then paste the printed password at
restic's `enter password for repository:` prompt. The password stays visible on screen and in
the terminal scrollback, so prefer one of the two options above.

## Tests

`./dev go-test` and `./dev go-lint` from the repository root.
