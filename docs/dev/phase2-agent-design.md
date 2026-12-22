# Phase 2 design – migration, agent side

> **Superseded in part by `docs/dev/phase2-design.md`** (the single phase 2 contract: names,
> field numbers, check ids, API, data model). Where they differ, that document wins; its
> "Decisions" P1–P34 list what changed here. This document stays as rationale and evidence.

This is the agent's part of migration (phase 2).

**Behaviour sources in the specification**

- the "Migrazione" section: phases A–D, rollback, the single-node guarantee, networks, images;
- the "Agente" section: the fixed operations "Controlli prima della migrazione", "Esporta
  immagine, importa immagine", "Cambia politica di riavvio", "Crea volume, crea rete";
- the phase 2 proofs.

**Owner decisions it follows (1 Dec, all fixed):**

- migration only between nodes registered in a Portainer;
- the volume backup is used, and a new one is made if none is recent;
- a hot copy is acceptable except for databases, with a short final stop to copy the last
  differences;
- a stack never runs on two nodes at once;
- external networks are read on the old node and recreated identical on the new one;
- locally built images are copied, with a warning before the start;
- published ports are checked free on the arrival node;
- the reverse proxy only gets a reminder;
- databases are copied only cold, in migration too.

**Phase 1 decisions it follows:**

- one long operation per node;
- the agent runs only fixed operations, with no free paths, commands or images;
- data is read by the agent on the node;
- one repository per stack;
- a stack restored in full on another node stays the same stack (10 Dec).

**Evidence**

- `spikes/phase2/` (M1–M6, run on 16 Dec on Engine 28.0.4 and 29.10.0: 157 PASS, 0 FAIL);
- stage 0 C6 and C7;
- stage 4 K4, K5 and K8;
- stage 6 B3 and B4;
- stage 10 R1 and R2.

**Docker sources**

- Engine API reference v1.48
  (https://docs.docker.com/reference/api/engine/version/v1.48.yaml): `/images/{name}/get`,
  `/images/load` and their `platform` parameter, `/distribution/{name}/json`,
  `/containers/{id}/update`, `/system/df` and its `type` parameter, `/networks/create`
  (`IPAM.Config[].AuxiliaryAddresses`, `EnableIPv4`), and `SystemInfo.Architecture` ("as
  returned by the operating system … `uname -m`");
- https://docs.docker.com/engine/containers/start-containers-automatically/
- https://docs.docker.com/engine/network/drivers/macvlan/ ("802.1Q trunk bridge mode": a
  dotted parent is created automatically)
- https://docs.docker.com/engine/network/drivers/ipvlan/
- https://docs.docker.com/engine/network/port-publishing/ ("`0.0.0.0` means any IPv4 or IPv6
  address")
- https://docs.docker.com/reference/cli/docker/image/save/ and `…/image/load/` (`--platform`,
  API 1.48+)

**Scope**

- In: the agent operations and their checks, their protocol messages (a proposal: no proto
  file or Go code changes in this branch), and the contract with the central.
- Out: the central orchestration, the API and the pages, the Portainer calls (stage 10
  "Portainer route"), and the reverse-proxy reminder.

## Summary: what is reused, what is new

Most of phase C already exists as restore mode 3 (stage 10, "full stack on another node"). The
agent side of migration therefore adds six operations and three additive fields. The rest is
reused unchanged.

| Specification step | Agent operation | Status |
| --- | --- | --- |
| A: nodes reachable | heartbeat, protocol version | existing |
| A: facts on the old node (sizes, networks, images, fixed addresses) | `migration.source.check` | **new** |
| A: ports, networks, macvlan parent, images, architecture, space, names, bind folders on the arrival node | `migration.check` | **new** |
| B1: volumes with Compose labels | `restore.volume.create` (+ Ferryway label) | existing |
| B1: external networks | `restore.network.create` (+ auxiliary addresses, IPv4 flag) | existing, 2 fields added |
| B2: hot precopy | `migration.copy` mode `HOT` | **new** |
| B2/B3: fill the volumes | `restore.data` (stack key "", per-item overwrite) | existing |
| B4: locally built images | `image.export` (old node), `image.import` (arrival) | **new** |
| C1: stop, restart policy "no" | `stack.stop{RELOCATE, set_restart_policy_no}` | existing |
| C2: final cold copy | `migration.copy` mode `FINAL` | **new** |
| C3: restore of the differences | `restore.data` | existing |
| before C4: the fixed addresses no longer answer | `network.address_probe` | **new** |
| C4: create the stack | Portainer API (central), or `restore.stack.recreate` | existing |
| C5: stack healthy on arrival | `stack.start{CHECK}` | existing |
| rollback | `stack.stop{RELOCATE}` (arrival), `stack.start{HELD, restore_restart_policy}` (old) | existing |
| D: delete the old stack | `stack.remove` | **new** |

**Why new types and not flags.**

- An agent that does not know a field ignores it (proto3).
- Stage 10 point 11 gives this rule for its checks.
- A hot copy sent as a flag on `backup` would make an old agent stop and restart the stack (a
  downtime the specification excludes in phase B).
- A final copy sent as `backup` is refused on a held stack (`stack_held`, stage 10 agent rule 1).
- A new type is answered `UNKNOWN_TYPE` by an old agent, so the central marks the node "agent
  too old for migration" (red).

## Resolved

1. **Published ports are read as declared** (M1).
   - The source list is the inventory's `InvContainer.ports`, read from
     `HostConfig.PortBindings`, so it includes stopped containers. `NetworkSettings.Ports` is
     empty for a stopped or created container.
   - An empty `HostIp` means every address of both families (port-publishing docs).
   - An empty host port (random) is not checked.
   - Containers in host network mode declare no ports. They are listed as `ports_undeclared`
     (yellow, owner question 10).
2. **What counts as occupied on the arrival node** (M1). Two sources, compared by protocol, port
   and address overlap:

   | Source | Gives | Level |
   | --- | --- | --- |
   | Node listeners: `/host/proc/1/net/{tcp,tcp6,udp,udp6}`, TCP state `0A`, UDP state `07` | Docker's published ports (with or without the userland proxy), host processes, host-network containers | red |
   | `HostConfig.PortBindings` of a running container | the same, from the Engine | red |
   | `HostConfig.PortBindings` of a stopped container with policy `always` or `on-failure` | comes back at the next node restart (M3), then one of the two fails | red (owner question 8) |
   | `HostConfig.PortBindings` of another stopped or created container | holds nothing now; it fails at its own start later | yellow |

   - **Overlap.** A wildcard (`0.0.0.0`, `::`, or an empty host IP) overlaps every address. A
     specific address overlaps itself and the wildcards. The Engine refuses all of these (M1:
     `127.0.0.1` against `0.0.0.0` in both directions). A different protocol does not overlap.
   - **Why the listener check matters.** Engine 28.0.4 does not refuse a port held by a host UDP
     listener: the container shadows it silently (M1). So the listener check is the only guard
     there, and it is red, not just a forecast of a start failure.
   - **A specific host address must exist on the arrival node** (red otherwise: the Engine
     refuses the start, M1). The local addresses come from `/host/proc/1/net/fib_trie` (`/32
     host LOCAL`) and `/host/proc/1/net/if_inet6`, read the same way on both Engines (M1).
   - **Unreadable sources are never green.** When `/host/proc/1/net/*` or `/host/sys/class/net`
     cannot be read or parsed, the check is yellow `not_available`, never green. Examples:
     `hidepid`, an LSM denial, a user-namespace remap, Docker in a container whose PID 1 does
     not own the node's network. The Engine-side part (`PortBindings`) still runs.
3. **No new privilege for the host checks** (owner question 1).
   - The arrival probe is the stage 10 probe container: the host's `/` read-only at `/host`, no
     network, `DAC_READ_SEARCH` only, `no-new-privileges`, the svc seccomp profile.
   - `/host/proc/1/net/*` is the network namespace of the host's PID 1. `/host/proc/net` resolves
     to the probe's own empty namespace, so it is never read.
   - `/host/sys/class/net` lists the host's interfaces.
   - All of this was readable as uid 65534 with every capability dropped (M1, M2), also on a real
     host (counts only).
   - Host network mode for a service container is not needed and not used.
4. **External networks** (M2, C7).
   - `migration.source.check` returns each network a container of the stack joins that is not
     the project's own (no `com.docker.compose.project` label of this project), and also the
     project's own networks for the description route (stage 10 mode 3).
   - Each comes as read at API 1.48: name, driver, options, labels, internal, attachable,
     `EnableIPv4`, `EnableIPv6`, IPAM driver and options, and pools (subnet, range, gateway,
     auxiliary addresses).
   - Created from exactly those fields, the inspect on the other node is identical, without
     `Id`, `Created` and `Containers`, in both directions 28 ↔ 29.
   - **Two additive fields are needed** on the existing messages: `IpamPool.aux_addresses`
     (`map<string,string>`, field 4) and `RestoreNetworkCreateParams.enable_ipv4` (`optional
     bool`, field 10). Both are compared in `existed`/`conflict`.
   - The central sends them only to an agent that answers `migration.check` (the version gate of
     "Why new types and not flags"). An older agent would ignore them silently.
5. **Network checks on the arrival node** (M2).

   | Case | Level |
   | --- | --- |
   | Same name with other settings | red (`network_conflict`, setting names) |
   | Same name and settings, other labels | yellow |
   | A pool overlapping a pool of any other network (the Engine refuses it: `Pool overlaps`) | red (`subnet_overlap`) |
   | Parent interface missing | red (`parent_missing`, with the list of candidate interfaces) |
   | Dotted parent `<base>.<vlan>` whose base exists | `vlan_created` (informational: Docker creates the VLAN link and deletes it with the network) |
   | Dotted parent whose base is missing | red (`parent_missing`) |
   | Another network of the same driver on the same parent | not a conflict (M2: two macvlans on `eth0`, a running container on each) |
   | A network of the other driver (macvlan against ipvlan) on the same parent, with a running container | red (`parent_busy`: the network is created, but the second container fails to start with "device or resource busy", M2) |
   | The same, with no running container | yellow (its containers would fail when they start) |

   - Candidate interfaces exclude `lo`, `docker0`, `br-*`, `veth*`, and the macvlan and VLAN
     links Docker made.
   - **Renamed parent.** The specification says Ferryway asks which interface to use. The
     central then sends `parent_override` in the check, and changes `options.parent` in
     `restore.network.create`. The agent keeps the VLAN suffix: with override `enp3s0`, the
     parent `eth0.50` becomes `enp3s0.50`. An interface that is a VLAN already (`enp3s0.50`, or
     `vlan50` with `DEVTYPE=vlan`) is the parent as it is. The rule is in the agent only: the
     check answers the parent it means (`MigrationNetworkState.parent`), and the central sends that
     one to `restore.network.create`.
   - `VLAN_CREATED` only for a parent the Engine can create: `<existing interface>.<1..4094>`, one
     dot. Anything else is `PARENT_MISSING`.
   - A missing undotted parent gets a misleading Engine message (`invalid subinterface vlan
     name`, M2), so the check never relies on the create error.
6. **Fixed addresses are probed before the arrival start** (M2).
   - Docker cannot see a fixed address in use on another node: node B started a container on
     `192.0.2.50` while node A's was running.
   - The order of the steps is the guarantee, as the specification says.
   - `network.address_probe` adds a check after the old node's stop and before the arrival
     start: a service container joins the external network with `NET_RAW` only and runs
     duplicate address detection (`arping -D` behaviour, sender `0.0.0.0`) for each fixed IPv4
     address of the definition (`IPAMConfig.IPv4Address`).
   - An answer is red: nothing is created, and the central rolls back.
   - IPv6 addresses and ipvlan L3 (no ARP) are not probed. They are reported `not_checked`
     (yellow in phase A).
   - The probe container gets one address from the network's IPAM range while it runs (owner
     question 2).
7. **Restart policy** (M3).
   - After a node restart, a stopped `always` container comes back. So does a stopped
     `on-failure` container whose exit code was not 0. `docker stop` after its timeout gives
     137, which contradicts the restart-policy page.
   - `unless-stopped` and `no` stay stopped.
   - The existing `SET_NO` sets "no" on every container whatever its policy, which is exactly
     what is needed.
   - Putting the policy back does not start a stopped container.
   - So phase C step 1 is `stack.stop{purpose = RELOCATE, set_restart_policy_no = true}`
     unchanged. At agent start a `RELOCATE` hold stays held (stage 10 agent rule 4). This covers
     the proof "a restarted old node keeps the old stack off".
8. **Copy without touching containers: `migration.copy`.**
   - It reuses the backup executor's copy part: service container, preflight probe, `--parent`,
     stage 6 snapshot layout and tags, unreadable files, journal, cancel, result resent. It has
     no stop, start or downtime limit.
   - **`HOT`** (phase B):
     - The stack is running, and is refused when held (`stack_held`).
     - Data snapshot tags are stage 6 tags plus `fw-copy=precopy` and `fw-migration=<id>`.
     - The stage 6 parent probe `--tag fw-stack=<id>,fw-kind=data` also returns it (M6). That
       is fine for speed. The central must not keep a deleted precopy as the next parent
       (point 17).
   - **`FINAL`** (phase C):
     - Requires `hold_operation_id` to be the active `RELOCATE` hold of the stack (`hold_missing`
       otherwise), and no container of the stack running. Both are checked before restic and
       again after it, each time on a new scan of the stack by its key: a redeploy gives its
       containers new ids. A scan that fails counts as running (`docker_unreachable`).
     - A container found running afterwards fails `started_during_copy`. So does one that started
       and stopped again meanwhile, and one recreated, added or removed. The snapshot is reported
       but must not be used.
     - Tags are those of stage 6. It is a real cold copy (copy kind `migration`).
   - Volumes and binds come from the stack, as in `BackupParams`.
   - M6 result: the cold copy after a precopy uploaded 4.7 of 30 MB, and the restore over the
     precopy skipped 25.4 MB. The data was identical.
   - **Databases:** the agent does not decide. The central never sends `HOT` for a stack with
     `has_database` (specification). The agent reports nothing about it.
9. **Volumes on the arrival node** (C6, R2, M5).
   - Created with `restore.volume.create`: the source volume's name, driver and options, its
     Compose labels, plus `io.ferryway.migration=<migration id>`.
   - Compose adopts such a volume with no warning and keeps the data.
   - A volume with the project labels but another name gets a Compose warning (M5), so names are
     never changed.
   - The Ferryway label marks volumes this migration filled. A retry after a rollback finds them
     non-empty and may overwrite them (`own_volumes`, point 12) instead of stopping on "volume
     not empty". The label lives on the Docker object, so the agent verifies it itself. The specification keeps them for a faster retry.
10. **Free space** (M5).
    - Needed bytes are apparent sizes (`st_size`). `/system/df?type=volume` gives the same number
      for local volumes, and a sparse file counts in full; restic restores files at full size.
    - `migration.source.check` measures with its probe (volumes read-only, binds through
      `/host`): bytes and file count per item. It does not use `/system/df`, which is
      local-volume only and also walks every volume of the node.
    - The arrival probe groups the needs by filesystem (`st_dev`) and reads `statfs` free space
      (`f_bavail × f_bsize`, the non-root figure, to be conservative):
      - volumes → `DockerRootDir`;
      - a bind folder → its nearest existing parent;
      - images → `DockerRootDir`, and also `/var/lib/containerd` when that exists (system
        containerd). The smaller free figure is used.
    - Images count 2 × tar bytes: after a load on the containerd store, `Size` was 2 × the tar
      (M4).
    - Red when free < need + margin (owner question 3). Distinct mounts on one disk can show
      different `st_dev`; the margin covers that.
11. **Architecture** (M5, K8).
    - `/info` `Architecture` is `uname -m`. It is mapped to the Go names images use:
      `x86_64`→`amd64`, `aarch64`/`arm64`→`arm64`, `armv7l`→`arm/v7`, `armv6l`→`arm/v6`, others
      as is.
    - Different values on the two nodes is red (specification).
    - The node platform is also the `platform` of image export and import.
12. **Names on the arrival node.**

    | Case | Level |
    | --- | --- |
    | Project key or a container name in use (`/containers/json?all=1`, label filter, M5; stage 10 `stack_exists`) | red |
    | Volume with the same name, non-empty, not ours | red |
    | Volume with the same name, empty, or carrying `io.ferryway.migration=<own_volumes value>` | green (`exists_reusable`; driver and options compared as `restore.volume.create`) |

    The Portainer stack name is checked by the central.
13. **Bind folders on the arrival node.** Path rules of stage 10 (points 19 and 25: protected
    paths and symlinks refused).

    | Case | Level |
    | --- | --- |
    | Path does not exist | green |
    | Exists and empty | green |
    | Exists, not empty, listed by the central as written by an earlier attempt of this migration (`own_paths`, from its `restore.data` results) | yellow (overwrite; a deviation from the specification's red, owner question 12) |
    | Exists, not empty, otherwise | red (specification) |
    | **Single-file bind** (the source path is a file) | red `file_bind` until the file exists on arrival (owner question 6) |

    A restore cannot write a single-file bind (stage 10 point 5), and Docker would create a
    directory in its place.
14. **Locally built images: detection** (K5, M4).
    - The rule is the specification's: an image is treated as local when the arrival node cannot
      pull it. `RepoDigests` is not a signal on the containerd store.
    - `migration.check` asks `GET /distribution/{ref}/json` for every image reference of the
      stack:

      | Answer | Meaning |
      | --- | --- |
      | 200 | `pullable`, with the registry digest |
      | 401, 403 (name unknown to Docker Hub) or 404 | `not_pullable` |
      | 500 or a timeout | `registry_unreachable` |
      | the ref is already on the node | `present` (its ID and whether a tag clashes, point 16) |

    - A `not_pullable` or `registry_unreachable` image that exists on the old node is copied.
      If it is missing there too, it is red (specification: "not pullable and cannot be
      copied").
    - **Moved tag.** For a pullable image the central compares the registry digest with the old
      node's `RepoDigests` entry for that repository. They are equal after a pull, on both
      stores (M4). A difference means that the tag now names another image than the one the old
      node runs (owner question 4).
    - The Engine API carries no registry credentials (stage 10 point 17), so a private-registry
      image counts as local and is copied.
15. **Image export** (M4).
    - `image.export` runs on the old node. Only references that are `Config.Image` of a
      container of the stack are accepted (names from the inventory, specification).
    - **The ref must still name the image the container runs.** The check is the ref's image
      `Id` against the container's `.Image`. They are equal for a container created from the
      current tag, and differ after the tag was rebuilt (M4, both Engines).
      - On a mismatch, the export refuses with `image_changed_locally`, and the check reports it
        in phase A (red; owner question 11). Exporting the ref would carry the newer build, not
        the running one.
      - The old image cannot be exported by its ID instead. On Engine 29 (containerd store) the
        container's `.Image` is no longer inspectable after the rebuild; the old image remains
        only as an untagged entry with another ID. On Engine 28 it stays inspectable (M4).
    - The agent streams `GET /v1.48/images/{ref}/get?platform=<node platform>`:
      - Save by reference: an ID drops the names (API reference).
      - With the platform, the save works on both Engines; an absent platform is an error.
    - The stream goes into one service container per image.
    - **Framing.** `runHelper` reads stdout as JSON lines, and stdin already carries the request
      with the repository secrets. So the tar follows the request line on stdin in frames:
      4-byte big-endian length plus bytes; a zero-length frame; then one trailer JSON line
      `{bytes, sha256, ok}`. `ok=false` means the Engine stream failed.
    - **Carrier inside the container.** restic 0.20.0 starts the `--stdin-from-command` command
      without its own stdin: `cat` as the command read nothing ("no data read", M4).
      1. The helper creates a FIFO on its tmpfs (`/tmp/fw-image.fifo`, 0600).
      2. It copies the framed stdin after the request line into the FIFO.
      3. It runs `restic backup --stdin-from-command --stdin-filename /images/<image id
         hex>.tar --host <node id> --tag fw-stack=<id>,fw-op=<op>,fw-kind=image --
         ferryway-agent image-relay /tmp/fw-image.fifo`.
      - M4 checked the FIFO route: content kept. A command that exits 1 leaves no snapshot.
    - `image-relay` reads the frames from the FIFO, writes the bytes to its stdout (restic), and
      exits 1 when the trailer is missing, `ok` is false, or the count or the sha256 differs.
      restic then writes no snapshot (M4: exit 130 with `wget` as the command, and the FIFO
      check above). With plain `--stdin`, a cut stream gives a snapshot of a truncated tar, so
      `--stdin` is not used.
    - restic exits 1 both for a refused stream and for its own errors. `image-relay` therefore
      leaves `/tmp/fw-image.fifo.cut` when the stream was bad: only then is the failure `stream`,
      else `restic`, with restic's message in the agent's log.
    - The container's `/tmp` is 1 GB, as in a backup. With a repository slower than the Engine's
      stream restic keeps several unfinished packs there, and 64 MB were full ("no space left on
      device": 150 MB image, repository limited to 5 MB/s).
    - Result per image: ref, source image ID, tar bytes, sha256, snapshot ID, `data_added`.
    - Repeating an export on the containerd store adds almost nothing. On the classic store it
      adds part of the tar again, because the classic export is not byte-stable (M4).
    - A copy row of kind `image` (stage 6 copy model) records it. The image is also usable for a
      later restore on another node (specification).
16. **Image import** (M4).
    - `image.import` runs on the arrival node. Parameters: repository (read grant), snapshot ID,
      expected refs, expected bytes and sha256, `replace_tag`.
    - **First pass:** the helper runs `restic dump <snap> /images/<id>.tar` and reads only the
      tar's headers and metadata files (`manifest.json`, `index.json`, `repositories`). The
      names a load would apply must all be among the expected refs, else
      `unexpected_tag` and nothing is loaded. Bytes and sha256 must match. Every expected ref must
      be among the names, else `image_corrupt` (`not_named`): the load would leave it untagged.
      - The Engine cleans entry names and follows links. So each of the three files must be there
        once, as a plain file under its own name; another spelling (`././manifest.json`), a second
        one, a link or one in a folder is `image_corrupt`, and so is a tar with neither
        `manifest.json` nor `index.json`.
      - `docker load` applies the names in the tarball.
      - A tar written through a compromised central (full repository access) could otherwise
        retag an image other stacks or Ferryway itself use.
    - **Tag clash.** A load moves an existing tag silently. On 28 the old image becomes
      untagged, and its containers keep running on it (M4). An expected ref present on the node
      with another image is therefore refused (`tag_exists`) unless `replace_tag`. It is refused
      always (`tag_in_use`) when a container outside the stack uses that ref (owner question 5).
    - **Second pass:** the helper dumps again. Its stdout is the raw tar and its JSON lines go
      to stderr. The agent demultiplexes the attach stream (stdcopy) into `POST
      /v1.48/images/load?quiet=1&platform=<node platform>`, counts bytes and sha256 as it
      streams, then inspects every expected ref.
      - M4 ran this raw call with `platform=linux/amd64` on a platform-filtered export, 28 → 29
        and 29 → 28.
      - **A failed load still answers HTTP 200.** The error is an `errorDetail` object in the
        JSON stream (M4: a cut tar gave 200 and "short read … unexpected EOF"). The agent parses
        every line, and any `error`/`errorDetail` fails `load`. The Engine's text is logged
        locally only.
    - The image ID is not compared: it differs across stores (M4). On a sha256 or count
      mismatch the operation fails `image_corrupt` and removes the refs it created.
    - Cost: the tar is read twice from the repository.
17. **Precopy lifetime** (central contract, specification). A precopy:
    - is marked (`fw-copy=precopy`);
    - is never counted by retention, and is never offered as a restore point;
    - is forgotten by the central (full access) when the migration closes, together with its
      metadata snapshot if one was written.
    - The stage 6 orphan scan must treat a data snapshot with `fw-copy=precopy` and a known
      `fw-migration` as known, not as an "unknown copy".
18. **Health on the arrival node.** `stack.start{CHECK}` after a Portainer create (stage 10 mode
    3, step 5), or the health part of `restore.stack.recreate`. Same rule as stage 10: running,
    not restarting, healthy when a healthcheck exists, or a run-once container that exited 0;
    300 s by default.
    - Evidence: stage 6 B2 (health wait), stage 4 K6 (health and start order), and the stage 10
      integration test (recreate then health).
    - Nothing new was run for phase 2: the check is the same whichever node the stack runs on.
19. **Removal of the old stack: `stack.remove`** (phase D, after the user's confirmation; a new
    destructive operation, owner question 13).
    - **Accepted only when** the stack has an active `RELOCATE` hold with the given id and no
      container of it runs (`not_held`, `running` otherwise).
    - **Removes:**
      - the stack's containers;
      - the listed volumes, only if each belongs to the stack (project label, or mounted by a
        container of the stack, stage 10 point 23) and no container outside the stack uses it;
      - the project's own networks when no other container is attached.
    - **Never removes:** external networks, images, bind folders (owner question 7), or anything
      of another stack.
    - **Journal:** the list is written to the journal before the first removal. A repeat after a
      lost result removes what is left, and reports what was already gone.
    - The relocate hold is then released (`pruned`, stage 10 rule 8).
    - For a Portainer stack the central first deletes the Portainer stack record
      (`DELETE /api/stacks/{id}`, central track). The agent removes what is left.
20. **Back to the old node** (specification command, until the final confirmation).
    - Uses existing operations:
      1. arrival `stack.stop{RELOCATE, set_restart_policy_no}`;
      2. only after it succeeds, old node `stack.start{HELD, restore_restart_policy}`, the same
         gate as stage 10's rollback (mode 3 table).
    - Data written on the arrival node after the switch is not copied back (specification
      warning).
21. **One long operation per node.** Every new operation takes the agent's long-operation slot
    (`internal/longslot`), the checks included: they run probe containers.
    - `migration.check` and `migration.source.check` are read-only and short.
    - The central runs the checks on the two nodes in parallel (stage 10 preflight rule).

## Operations (agent, proposal)

Field numbers 320–326 in `Operation.typed_params` and `OperationResult.typed_result`.
Additive fields: point 4. `migration.check` takes names, refs and paths from the central, read
only (owner question 14). Every result has a failure enum and a `detail` made of the code plus
object names. A detail never carries a secret, file content, image content or an Engine error
text: Engine errors are reported as a class, as in stage 10.

| Type | Node | Parameters | Does | Main failures / findings | Timeout (default / max) |
| --- | --- | --- | --- | --- | --- |
| `migration.source.check` | old | stack_key | probe: bytes and files per volume and bind; network specs (point 4); fixed addresses per container and network; image facts (ref, ID, `RepoDigests`, `Size`, OS/arch/variant, `Identity` when the API has it); node platform; host-network containers | stack_unknown, helper | 30 min / 2 h |
| `migration.check` | arrival | ports, networks (+ `parent_override`), image refs (+ source digests), source platform, items with bytes (volume, bind, image), names (project key, containers, volumes), `own_volumes` label value, `own_paths`, margin | probe (point 3), Engine reads, registry checks; per check `level` (red/yellow/green), code, names | see points 2, 5, 10–14 | 10 min / 30 min |
| `migration.copy` | old | `BackupParams` fields + mode `HOT`/`FINAL` + `hold_operation_id` + migration id | copy without stop or start (point 8) | stack_held, hold_missing, running, started_during_copy, + backup failures | 24 h |
| `image.export` | old | repository (append grant), stack_id, refs | point 15 | image_missing, not_in_stack, image_changed_locally, by_digest, stream, restic | 30 min / 6 h |
| `image.import` | arrival | repository (read grant), per image: snapshot, refs, bytes, sha256; replace_tag | point 16 | unexpected_tag, tag_exists, tag_in_use, image_corrupt, load | 30 min / 6 h |
| `network.address_probe` | arrival | network name, IPv4 addresses (≤ 64), timeout | point 6 | network_missing, not_probeable (ipvlan L3, IPv6); per address `answered` (+ MAC) | 2 min |
| `stack.remove` | old | stack_key, hold_operation_id, volumes | point 19 | not_held, running, volume_in_use, volume_outside_stack, remove_failed | 10 min |

Service containers added to the stage 10 table:

| Action | Mounts | Network | Capabilities | Secrets |
| --- | --- | --- | --- | --- |
| migration probe (both checks) | host `/` read-only at `/host`; volumes read-only at `/probe/<i>` | none | DAC_READ_SEARCH | none |
| image export | none | agent's | none | repository (stdin, before the frames) |
| image import (both passes) | none | agent's | none | repository |
| address probe | none | the external network being probed | NET_RAW | none |
| migration copy | as the stage 6 backup container | agent's | as stage 6 | repository |

## Central contract (sequence the agent expects)

1. **Phase A** (stack running).
   - Old node `migration.source.check`; arrival `migration.check`, in parallel.
   - The central adds its own checks: nodes, Portainer, names in Portainer, `has_database`, the
     recent copy.
   - Red blocks; yellow needs an explicit acceptance (specification).
2. **Phase B** (stack running).
   1. Arrival `restore.network.create` for the missing external networks, with the parent
      override applied.
   2. `restore.volume.create` for each volume, with Compose labels + `io.ferryway.migration`.
   3. A precopy:
      - no database and the newest copy older than 24 h: old node `migration.copy{HOT}`;
      - a database: the last cold copy, however old (specification); none at all: owner
        question 9.
   4. Arrival `restore.data{stack_key = "", items, overwrite per own target}`.
   5. For local images: old node `image.export`, then arrival `image.import`.
3. **Phase C** (stack stopped).
   1. Old node `stack.stop{RELOCATE, set_restart_policy_no}`.
   2. Old node `migration.copy{FINAL, hold_operation_id}`.
   3. Arrival `restore.data` with the final snapshot (overwrite of own targets).
   4. Arrival `network.address_probe` for the fixed addresses.
   5. Portainer create (or `restore.stack.recreate`).
   6. Arrival `stack.start{CHECK}`.
   7. The switch: the stack row changes node (stage 10, "stack identity").
   - Failures before the switch follow the stage 10 mode 3 rollback table, with the arrival stop
     before the old node's start.
4. **Phase D.** On confirmation: Portainer delete (central), then old node `stack.remove`; then
   the central forgets the precopy snapshots. With no confirmation after 7 days, a reminder goes
   out (central).

## Owner questions (defaults adopted)

1. **Controllo porte e interfacce sul nodo di arrivo senza privilegi nuovi.** Il controllo legge
   `/proc/1/net` e `/sys/class/net` dell'host dal container di servizio già esistente, in sola
   lettura e senza rete. *Default:* sì, così. In alternativa si userebbe un container in
   modalità rete host.
2. **Sonda ARP sugli indirizzi fissi (macvlan/ipvlan).** Dopo il fermo sul vecchio nodo, un
   container temporaneo con il solo `NET_RAW` entra nella rete esterna. Per pochi secondi prende
   un indirizzo dall'intervallo della rete e controlla che gli indirizzi fissi non rispondano
   più. *Default:* sì, solo IPv4. IPv6 e ipvlan L3 risultano «non controllati» (giallo).
3. **Margine di spazio su disco.** *Default:* dati + 10% + 1 GiB. Le immagini contano il doppio
   della loro dimensione esportata.
4. **Tag spostato nel registry.** Il nodo di arrivo scaricherebbe un'immagine diversa da quella
   in uso sul vecchio nodo. *Default:* giallo, e Ferryway copia l'immagine del vecchio nodo
   (stessa versione) invece di scaricarla. In alternativa scarica la nuova.
5. **Tag già presente sul nodo di arrivo con un'altra immagine.** *Default:* rosso se un
   container di un altro stack lo usa, altrimenti giallo con conferma. Con la conferma il tag
   passa all'immagine copiata.
6. **Bind di un singolo file** (per esempio un file di configurazione). Il ripristino non scrive
   file singoli. *Default:* rosso finché il file non esiste sul nodo di arrivo; l'utente lo
   copia a mano. In alternativa Ferryway lo copia dalla copia.
7. **Fase D: cartelle in bind sul vecchio nodo.** *Default:* Ferryway elimina container, volumi
   e reti del progetto. Le cartelle in bind restano e vengono elencate per l'eliminazione a mano.
8. **Porta dichiarata da un container fermo sul nodo di arrivo.** *Default:* rosso se ha la
   politica `always` o `on-failure`, perché riparte a un riavvio del nodo. Giallo con conferma
   negli altri casi.
9. **Stack con database senza nessuna copia a freddo.** *Default:* in fase B Ferryway fa un backup
   normale, con fermo e riavvio come un giro, e mostra l'avviso. Non fa mai una copia a caldo.
10. **Container in modalità rete host sul vecchio nodo.** Le porte non sono dichiarate e non si
    possono controllare. *Default:* giallo con conferma.
11. **Immagine locale ricostruita dopo l'avvio del container.** Il tag ora indica una build più
    nuova di quella in esecuzione, e su Engine 29 la vecchia non si può più esportare. *Default:*
    rosso. L'utente può confermare di copiare la build attuale del tag oppure ridistribuire lo
    stack sul vecchio nodo prima di migrare.
12. **Riprova dopo un ritorno indietro: cartelle in bind già riempite.** Le specifiche dicono
    rosso per una cartella in bind non vuota sul nodo di arrivo. Le cartelle scritte dal
    tentativo precedente della stessa migrazione risulterebbero rosse. *Default:* giallo con
    conferma, solo per i percorsi che il centrale ha registrato come scritti da quella
    migrazione. Per i volumi basta l'etichetta Ferryway sull'oggetto Docker.
13. **Nuova operazione distruttiva `stack.remove` (fase D).** Non è nella tabella delle operazioni
    fisse delle specifiche, che però chiedono di eliminare stack, container e volumi vecchi dopo
    la conferma. *Default:* l'operazione si aggiunge, limitata a uno stack fermo con hold
    `RELOCATE`, ai suoi container, ai suoi volumi non usati da altri e alle reti del progetto.
    In alternativa l'utente elimina a mano o via Portainer.
14. **Controlli del nodo di arrivo con nomi e percorsi mandati dal centrale.** Le specifiche
    chiedono che i nomi vengano dall'inventario dello stack e vietano i percorsi liberi. Sul nodo
    di arrivo lo stack non esiste ancora. *Default:* `migration.check` accetta dal centrale
    porte, nomi, riferimenti di immagini e percorsi in bind, solo in lettura, con le regole dei
    percorsi della fase 10, e risponde soltanto esiste, vuoto, file o spazio libero (come fa già
    `restore.data.check`). In alternativa li legge dalla copia più recente (servirebbe sempre una
    copia prima dei controlli).


## Open technical points

1. Portainer was not run in the phase 2 spikes. Two things remain to test in the central track:
   - what Portainer's stack delete removes (volumes?) on 2.39 and 2.45;
   - whether a stack name used on another environment is refused (stage 10 open point 2).
2. The ARP probe crossed a Linux bridge between two dind nodes, not a physical switch (M2).
   Switch port security or a promiscuous-mode policy on the parent could hide answers. The
   ordering of the steps stays the main guarantee.
3. `image-relay` framing and the two-pass import are designed but not built. The spike checked
   the pieces with shell commands: `wget` and `cat` of a FIFO as the `--stdin-from-command`
   command, and a raw `POST /images/load` from Python.
4. The classic store's export is not byte-stable, so repeated exports of a large image re-upload
   part of it. Retention of `fw-kind=image` snapshots is a central question: keep only the
   newest per image ID.
5. A system containerd (`/var/lib/containerd`) was not present in the spikes. The free-space rule
   reads both locations.
6. Engine 28's missed UDP conflict was seen with a host process (M1). Two containers on the same UDP
   port on Engine 28 were not tried; the listener check covers both cases.
7. The IDs an Engine 29 container shows for its image after the tag moved were not traced
   further (`.Image` versus `ImageManifestDescriptor` versus the untagged entry). The design
   only relies on the equality check of point 15.

## Open points closed (branch `p2-open-agent`)

`./dev go-it-migration-cross` runs the agent's own code on two Docker-in-Docker engines of
different image stores, 28.0.4 (classic) and 29.10.0 (containerd), that share one repository.

1. **Image export and import across stores.** An image built with `docker build` goes 28 → 29 → 28
   and 29 → 28 → 29.
   - The id differs between the stores; the layers (`RootFS.Layers`), command and environment are
     equal, and the image runs.
   - The agent asks for an image by its reference and never by the id of the other node. To tell
     whether a reference already names the tar's image it reads the two ids that image can have
     from the tar: the digest of its configuration (`manifest.json` `Config`: the id on the
     classic store) and the digest of its manifest (`index.json`: the id on the containerd store).
   - When the present id is one of the two, `image.import` answers `loaded` without loading again,
     without `replace_tag`, also when a container uses the reference. So a repeat after a lost
     result or a killed agent does not stop on its own earlier load.
   - **Limit.** An image built on the containerd store that went through a classic one comes back
     with another manifest digest. On its first node it is taken for another image: `TAG_EXISTS`,
     or `TAG_IN_USE`. The refusal is the safe side; `replace_tag` loads it.
   - **By digest.** The tar of `name@sha256:...` carries no name, and after a load neither engine
     knows that reference (`docker save` and `docker load` on 28.0.4 and 29.10.0, both ways). Such
     an image reaches the arrival node by a pull only. `image.export` refuses it at once
     (`BY_DIGEST`), so the pre-copy fails and the stack is not touched.
2. **`restore.stack.check`** exists since stage 10 and creates nothing. It stopped at a missing
   image, before the host-access rule, and in phase A a local image is always missing on the
   arrival node. It now goes through the host-access rule and the file comparison first and
   reports `IMAGE_UNAVAILABLE` last. The first failure wins, in this order: `STACK_EXISTS`,
   `UNSAFE_SETTING`, `FILES_DIFFER`, `IMAGE_UNAVAILABLE`.
3. **A restart never brings the stack up on a node a relocate stop left.**
   - A stop that ended was already safe: policy "no" everywhere, a hold that only `stack.start`
     releases.
   - A stop the restart cut was undone: the agent started the containers again and put the
     policies back, on the arrival node of a rollback, and for a stage 10 remnant while the stack
     ran on its new node. The next agent start now finishes the stop. The same when the restart cut
     the undo of a stop the Engine refused, which is what a node going down does.
   - When the Engine or the journal refuses to finish it, nothing is started either. The hold stays
     `stopping`, the operation has no result (`running` in `Resync`), and the agent tries again
     every 30 s while the node is idle and at each start; the result goes out when the stop is
     done. A `stack.start` `HELD` naming that hold still starts the stack, and the stop then ends
     `FAILED`. Until the stop is done a new `stack.stop` answers `HELD` and `stack.remove`
     `HOLD_MISSING`. Unit tests only.
   - A stop that had ended (failed and undone) and whose hold could not be written any more is
     closed at the next start; nothing is started.
   - Before the agent runs again, Docker itself starts the containers whose policy the cut stop had
     not changed yet; the agent then stops them. The stop has no result until then, so the central
     starts nothing on the other node.
   - `docker stop` of the agent cancelled, and so undid, such a stop. It now goes on; what is left
     is finished at the next start.
   - A cancel by the central, and a stop the Engine refuses while the agent lives, still undo it.
   - Proved in the unit tests with a cut before every Engine call, and on both engines: the agent
     dies between two stops, the engine restarts, nothing of the stack runs (policies `always`,
     `unless-stopped`, `on-failure`, `no`), a control container with `always` does.
4. **`stack.remove` stays inside the stack.** Four ways out were closed:
   - a volume with another project's label (Compose `external: true`) that only this stack mounted
     was deleted: kept, `outside_stack`;
   - a network joined by a stopped container of another stack was removed, because the Engine lists
     only running containers in a network and lets it go (both engines): kept, `attached`;
   - without a stack key any unused network could be named: only one this agent created now
     (`created-networks/<network id>` in the state directory), else `outside_stack`. The record
     says that this agent made it, not for which migration (`restore.network.create` carries no
     migration id): the central names the networks of its own ledger only, and of those only the
     ones the migration created;
   - the Engine resolves a name as the start of a network id: a network of another name is not it.

   Two gaps on the other side are closed too. The hold records the named volumes its containers
   mount: Portainer deletes a stack with its containers before this operation, and a volume without
   the project's label was then kept as `outside_stack`. An object the Engine refuses to remove
   (`remove_failed`) no longer ends in a success: the rest is removed, the operation is `FAILED`
   (`DOCKER`), and a repeat with a new id goes on.

What each operation leaves when the agent is killed at its worst moment. Every one ends `FAILED`
(interrupted) in `Resync`, and its id is never run again.
Tested: `stack.remove` cut before each removal (unit tests), a repeated `image.import` after its load
(both engines), the start sweep (unit tests, stage 10). The other rows come from reading the code.

| Operation | Left behind | Then |
| --- | --- | --- |
| `migration.source.check`, `migration.check` | the probe container (read-only, no network) | removed at the next agent start |
| `network.address_probe` | the probe container with one address of the network | it ends by itself in seconds; removed at the next start |
| `migration.copy` | the restic container, which may finish: a snapshot whose id is not known here (`copy_outcome_unknown`); a stale lock when killed | stopped and removed at the next start; no container of the stack is touched |
| `image.export` | no snapshot when the stream was cut (the relay sees no trailer); one the central does not know (`fw-kind=image`, `fw-op=<id>`) when it was complete | the central's orphan scan |
| `image.import` | nothing before the load ends; the loaded image with its reference after it | a repeat recognises it (1) |
| `stack.remove` | the objects not removed yet; the hold, unless its containers are gone (then pruned) | a repeat with a new id reads the journaled plan: it removes the rest, a volume known only by a removed container's mounts included, and keeps an object made again since |

- Cancel and time limit: `stack.remove` runs to its end once the plan is written (at most 30
  minutes) and reports what it did; before that nothing is removed. A cancelled `image.import`
  waits for the Engine to end the load, then removes the references it created. Images done before
  the cancel are in the result of both image operations.
- One operation at a time: all of them, `migration.copy` and the backups included, take the node's
  one long-operation slot.

The open technical points above, 22 Dec:

- **3** is built and tested, and the 28 ↔ 29 gap of `phase2-design.md` (points 2 and 10) is closed.
- **6** closed, tried on 28.0.4 and 29.10.0. A second container on the same UDP port and address is
  refused by both engines ("port is already allocated"). With `0.0.0.0:5354/udp` taken, a second
  container on `127.0.0.1:5354/udp` starts on 28 and is refused on 29. `migration.check` reports
  both as conflicts, since a wildcard overlaps every address (`ports.go`).
- **7** closed. After the tag moved, `.Image` of the container keeps the old id on both engines, so
  the equality check of point 15 answers `IMAGE_CHANGED_LOCALLY`. On 29 the old id can no longer be
  inspected (28 keeps the image without a name), and `ImageManifestDescriptor` holds the platform
  manifest's digest, which is not the image id.
- **1** belongs to the central track. **2** needs a physical switch, and a real host reboot
  (`phase2-design.md` point 6) a real host: both engines above were restarted as containers. **4**
  is how the classic store works. **5** needs a node with a system containerd.
