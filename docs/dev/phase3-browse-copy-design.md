# Browse a copy and download from it

Phase 3. Today a single file comes back through a restore into a new volume. Here an administrator
opens a copy from the stack's list, walks its folders and downloads a file or a folder. Status:
central, web and manual written.

## Points

1. **Who.** Administrators only: a copy holds the data of the stack, passwords included. Opening
   one takes a step-up code, once; it stays open for that user for 15 minutes after the last
   use, at most an hour, and closes with the central. Nothing is stored in the database.
2. **Where it runs.** On the central, against the repository the copy lives in (the second
   destination too). No node takes part, so a copy opens also when its node is off or lost.
3. **What is shown.** The volumes and bind folders of the copy's manifest, then their content one
   folder at a time (`restic ls --json <snapshot> <folder>`, not recursive). The metadata snapshot
   (definition and secrets of the stack) is never reachable: every path must be inside an item of
   the manifest. Name, kind, size and date; at most 5000 entries per folder, and the page says
   when there are more.
4. **Download.** A file with `restic dump`, a folder with `restic dump --archive zip`, streamed
   and never written on the central's disk. Links, pipes and devices are listed, not downloadable
   alone (restic refuses them). If restic fails halfway the connection is cut, so the browser
   reports a failed download instead of saving a short file as good.
5. **Safe answers.** `application/octet-stream`, `Content-Disposition: attachment`, `no-store`: a
   file of a copy never opens as a page of Ferryway.
6. **Locks.** The repository is marked as in use by the central (`LOCKS.central_writer`) for each
   list or download: maintenance waits, backups and restores go on. During maintenance the answer
   is "try again later". Two downloads at a time.
7. **Record.** The audit log says who opened which copy and which path was downloaded.

## Checked with restic 0.20.0 (28 Dec, local repository)

- `ls --json <snapshot> <folder>` prints the snapshot, the folder and its direct entries, one JSON
  object per line. For a folder that does not exist it prints only the snapshot and exits 0: that
  is "not found".
- `dump` of a link: "should be a file, but is a symlink"; of a missing path: exit 1.
- `dump --archive zip` of a folder contains links and pipes too, names with newlines included.

## Routes

- `POST /copies/{id}/browse` (administrator, step-up): the items and a ticket.
- `GET /copies/{id}/files?ticket=&path=`: one folder.
- `GET /copies/{id}/download?ticket=&path=`: the file or the zip.

The ticket is random, bound to the user and the copy, and useless without the user's session.

## Tests

- Paths outside the items, `..`, the metadata snapshot, another user's ticket, an expired one.
- With the real restic: list, file, folder, names with spaces and newlines, a pack removed halfway
  through a download, the refusal during maintenance.
