# Phase 2 checks – migration, agent side

Real runs behind `docs/dev/phase2-agent-design.md`. All names and values are invented test data
(RFC 5737 addresses, `example`, `node-example`). Every Docker object created on the host is
named `p2-design-agent-*` (set `PFX` to change it), and only those are removed. The "nodes" are
privileged Docker-in-Docker daemons on a private network:

| Node | Image | Engine | API | Image store |
| --- | --- | --- | --- | --- |
| A | `docker:28.0.4-dind` | 28.0.4 | 1.48 | classic `overlay2` |
| B | `docker:29.10.0-dind` | 29.10.0 | 1.57 | containerd (`overlayfs` snapshotter) |
| C (M1 only) | `docker:29.10.0-dind --userland-proxy=false` | 29.10.0 | 1.57 | containerd |

Listeners, dummy and VLAN interfaces and daemon restarts happen inside the node containers,
never on the host. No host port is published. Other tools: restic 0.20.0, rclone 1.76.1,
registry 3.0.0, busybox 1.37, Compose plugin 5.7.1 of the dind image (M5).

Run everything with `./run-all.sh` (a few minutes; logs in `out/`, host paths masked). Each
script also runs alone and starts the nodes it needs; `source lib.sh; cleanup` removes them.

| Script | What it checks | Result (16 Dec 2026) |
| --- | --- | --- |
| `m1-ports.sh` | Declared versus runtime ports; the node's listeners read by an unprivileged probe through `/host/proc/1/net`; what the Engine refuses at start | PASS. Engine 28 does not refuse a port held by a host UDP listener. Node addresses read from `fib_trie` |
| `m2-networks.sh` | macvlan and ipvlan copied from inspect (28 → 29 and 29 → 28); parent rules; overlaps; two networks on one parent with containers; fixed address and ARP probe | PASS. macvlan and ipvlan cannot share a parent in use |
| `m3-restart-policy.sh` | Which stopped containers come back after a node restart; policy "no" and back | PASS. `on-failure` comes back after a non-zero exit |
| `m4-images.sh` | Built images on both stores, registry check, export into restic, cut stream, restic command stdin and FIFO; raw `POST /images/load` with `platform` across stores; a failed load; tag clash; a tag rebuilt locally; `platform` | PASS |
| `m5-space-names.sh` | Sizes, free space per filesystem, bind folders, names, architecture; Compose adopting a labelled volume, and its warning for a misnamed one | PASS |
| `m6-hot-cold-copy.sh` | Hot precopy, stop, cold copy with `--parent`, restore over the precopy | PASS |

Run on 16 Dec 2026: 157 PASS, 0 FAIL, every script exited 0, nothing left over (`run-all.sh`).

## Findings

**M1 – ports**

- A stopped or created container keeps its bindings only in `HostConfig.PortBindings`.
  `NetworkSettings.Ports` is empty for those containers. A created container holds no
  listener, so a second container takes its port, and the first one then fails at its start.
- The probe used `--network none`, `--cap-drop ALL` and uid 65534, with `/` mounted read-only at
  `/host`. It reads the node's listeners from `/host/proc/1/net/{tcp,tcp6,udp,udp6}`:
  - Docker's own published ports, with or without the userland proxy. With the proxy off, the
    Engine still keeps a bound socket per port.
  - host processes;
  - host-network containers.
  - `/host/proc/net` is the probe's own (empty) namespace.
  - The same read also worked on the real host (Engine 29.10); only line counts were printed.
- The Engine refuses a start (`failed to set up container networking`) in these cases:
  - a port held by a container, a host TCP listener or a host-network container;
  - `127.0.0.1` against `0.0.0.0`, in both directions;
  - a host address that is not on the node.
  - The same port with the other protocol is accepted.
- **Engine 28.0.4 started a container on a UDP port that a host process held.** It gave no
  error, and the container silently shadows the listener. Engine 29.10 refuses it. The probe
  check is the only guard on Engine 28.
- The node's local IPv4 addresses, a dummy `192.0.2.10` among them, were read by the same
  probe from `/host/proc/1/net/fib_trie` (`/32 host LOCAL`), and the IPv6 ones from
  `/host/proc/1/net/if_inet6`. This worked on all three nodes.

**M2 – networks**

- An inspect at API 1.48 gives name, driver, options, labels, internal, attachable, IPv4 and
  IPv6 flags, the IPAM driver and pools (subnet, range, gateway, auxiliary addresses).
  `POST /networks/create` from those fields gives an identical inspect on the other node,
  without `Id`, `Created` and `Containers`. This held in both directions.
  - Engine 28 reports `EnableIPv4` at API 1.48.
- A dotted parent (`eth0.50`):
  - Docker creates it as VLAN 50 of `eth0`, and deletes it with the network.
  - A sub-interface that existed before is kept when the network is removed.
- A missing parent is refused, with a misleading message for an undotted name: `invalid
  subinterface vlan name nosuch0`. A dotted parent with a missing base gets `-o parent
  interface was not found on the host`.
- A second macvlan on the same parent with another subnet is accepted, and both networks carry
  a running container.
- A macvlan and an ipvlan on the same parent: the second network is created, but its container
  fails to start ("device or resource busy"). This happened on 28 and 29.
- A subnet that overlaps any existing network of the node is refused (`Pool overlaps`).
- The interface list is readable unprivileged from `/host/sys/class/net`.
- Fixed address on macvlan:
  - The Engine of node B started a second container on `192.0.2.50` while node A's was
    running. Docker cannot see other nodes.
  - `arping -D` (sender `0.0.0.0`, only `NET_RAW`) from a container on node B's macvlan saw A's
    address answer (exit 1). It saw no answer once A's container was stopped (exit 0).

**M3 – restart policy across a node restart** (same on 28 and 29)

- `always`, stopped by hand: running again after the restart.
- `on-failure:3`:
  - stopped by `docker stop` after the timeout (exit 137): **running again**;
  - exit 0: stays stopped.
  - The restart-policy page says on-failure "doesn't restart the container if the daemon
    restarts"; this run contradicts it for a non-zero exit.
- `unless-stopped` and `no`: stay stopped.
- After `POST /containers/{id}/update` set `RestartPolicy` to "no" on a stopped container, it
  stays stopped. Putting the old policy back (with the retry count) does not start it.

**M4 – images**

- Node A (classic store), a built image:
  - no `RepoDigests`;
  - no `Identity` at API 1.48.
- Node B (containerd store), a built image:
  - `RepoDigests` holds a local digest;
  - `Identity.Build` is present at API 1.57 (K5).
- `GET /distribution/{name}/json` from either node answers:

  | Image | Answer |
  | --- | --- |
  | name unknown to Docker Hub | 403 |
  | unknown tag on a reachable registry | 404 |
  | unreachable registry | 500 |
  | pulled image | 200, with the digest |

  - After a pull, the digest in `RepoDigests` for that repository equals the registry digest.
    A tag moved in the registry shows as a different digest.
- Export with `GET /v1.48/images/{ref}/get`:

  | Store | Image `Size` | tar | Same export again |
  | --- | --- | --- | --- |
  | 28 classic | 7.42 MB | 7.68 MB (layers uncompressed) | adds 0.7–1.6 MB to restic (the tar is not byte-stable) |
  | 29 containerd | 12.8 MB | 5.23 MB (compressed blobs) | adds under 1 KB |

  - After the load on 29, the 7.68 MB tar from 28 shows `Size` 15.2 MB.
- `restic backup --stdin-from-command -- <command>`:
  - The command printed part of the tar and exited 1: restic exited 130 and wrote no snapshot.
    - Plain `--stdin` with a cut stream wrote a snapshot of the truncated tar.
  - restic 0.20.0 does not pass its stdin to the command: `cat` read nothing ("no data read").
  - A FIFO on `/tmp` carried the stream instead: a parent wrote into it and `cat /tmp/f` was
    the command. The content was kept, and with `exit 1` there was no snapshot.
- `restic dump` into a raw `POST /v1.48/images/load?quiet=1&platform=linux/amd64` worked in both
  directions (28 ↔ 29), on a platform-filtered export, and the image runs.
  - The image ID differs across stores.
  - An existing tag is moved to the loaded image without asking. On 28 the message is
        "renaming the old one … to empty string".
  - A cut tar answers HTTP 200, with `errorDetail` ("short read … unexpected EOF") in the JSON
    stream.
- A tag rebuilt after a container was created from it:
  - The container's `.Image` equals the ref's `Id` for a container of the current build, and
    differs for the older container (28 and 29).
  - On 29 the older container's `.Image` is no longer inspectable; the old image remains only as
    an untagged entry with another ID. On 28 it stays inspectable.
- `platform` (API 1.48) on save:
  - With the platform present, the save works on both Engines.
  - An absent platform is an error (28: 500, 29: 404).
  - Without the parameter, the containerd store saves the variants it has.

**M5 – space, names, architecture**

- `GET /system/df?type=volume` `UsageData.Size` equals the sum of `st_size`, so a sparse file
  counts in full. restic restores files at full size.
- The probe reads free space with `statfs` on the nearest existing parent of a missing path.
- The probe tells existing non-empty, existing empty and missing bind folders apart.
- Volumes mounted read-only show their entries.
- `/info` `Architecture` is the `uname -m` value (`x86_64`). Images use the Go name (`amd64`).
- A project name in use is found with `GET /containers/json?all=1` and a label filter.
- Compose adopted a pre-created `example_data` volume that carried its Compose labels plus
    `io.ferryway.migration`. It gave no warning, and the data was kept.
- A volume with the project labels but another name gave a warning (Compose 5.7.1): "carries
  the compose label … but does not match the compose file".

**M6 – hot then cold copy**

- 30 MB in 300 files, with a writer changing a file every 0.2 s.
- The hot copy was written while the volume changed (tag `fw-copy=precopy`).
- After the stop, the cold copy with `--parent` added 4.7 of 30 MB.
- The restore over the precopy (`--delete`) skipped 25.4 MB and wrote 4.6 MB.
- The arrival volume was identical (sha256 of every file).
- The stage 6 parent probe (`--tag fw-stack=<id>,fw-kind=data`) also returns the precopy.

## Limits

- One host: the nodes share a kernel and a bridge, so the ARP probe crossed a Linux bridge,
  not a physical switch. The parent interfaces are the nodes' `eth0`.
- The containerd store was the Engine's own (no system containerd at `/var/lib/containerd`).
- Compose in M5 is the dind image's 5.7.1 plugin, not the agent's 5.8.0 standalone binary.
- Portainer was not run here. Stack creation on the arrival node is the central's part (stage 10
  "Portainer route").
- Several runs stopped on errors in the spike scripts themselves, and each was fixed:
  - an unset variable (M1);
  - a parser that failed on `wget` headers mixed into the body (M4);
  - an image ID read after the tag had moved (M4);
  - pipelines that exited under `pipefail` when a refusal was expected (M2, M4);
  - a match that missed Compose's escaped quotes (M5).
  - `run-all.sh` now reports a script that exits early. The final `run-all.sh` ran once from a
    clean state.
