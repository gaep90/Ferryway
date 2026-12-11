"""K8: the inventory calls of the agent, raw, against several daemons and API versions.
Usage: python3 k8_inventory.py <name>=<base url>[@<api version>] ...   (base url: http://host:2375)
Prints key names per call and the differences between targets, plus the fields the design needs.
Only fw-s4-* objects are inspected; no IDs or env values are printed."""
import json, sys, urllib.request

DATA_MAPS = {"Labels", "Options", "ExposedPorts", "Volumes", "PortBindings", "Networks", "Ports",
             "DriverOpts", "Containers", "Runtimes", "IndexConfigs", "Plugins", "Tmpfs", "Sysctls",
             "StorageOpt", "Annotations", "annotations", "Mirrors", "Subnets", "Data", "ConfigData", "Metadata"}
FAILED = 0


def get(base, path):
    with urllib.request.urlopen(base + path, timeout=30) as r:
        return json.loads(r.read())


def keys(o, p="", out=None, depth=0):
    out = set() if out is None else out
    if depth > 4:
        return out
    if isinstance(o, dict):
        for k, v in o.items():
            name = "*" if p.rstrip(".").rsplit(".", 1)[-1] in DATA_MAPS else k
            out.add(p + name)
            keys(v, p + name + ".", out, depth + 1)
    elif isinstance(o, list):
        for x in o:
            if isinstance(x, dict):
                keys(x, p[:-1] + "[].", out, depth + 1)
    return out


def collect(base):
    r = {"version": get(base, "/version"), "info": get(base, "/info")}
    cs = [c for c in get(base, "/containers/json?all=1") if c["Names"][0].startswith("/fw-s4-")]
    r["containers/json"] = cs
    r["containers/{id}/json"] = {c["Names"][0][1:]: get(base, f"/containers/{c['Id']}/json") for c in cs}
    vols = [v for v in (get(base, "/volumes").get("Volumes") or []) if v["Name"].startswith("fw-s4-")]
    r["volumes"] = vols
    r["volumes/{name}"] = {v["Name"]: get(base, f"/volumes/{v['Name']}") for v in vols}
    nets = [n for n in get(base, "/networks") if n["Name"].startswith("fw-s4-")]
    r["networks"] = nets
    r["networks/{id}"] = {n["Name"]: get(base, f"/networks/{n['Id']}") for n in nets}
    imgs = get(base, "/images/json")
    used = {c["ImageID"] for c in cs}
    r["images/json"] = [i for i in imgs if i["Id"] in used]
    r["images/{id}/json"] = {i["Id"]: get(base, f"/images/{i['Id']}/json") for i in r["images/json"]}
    return r


def keyset(data, call):
    v = data[call]
    if isinstance(v, dict) and call.endswith("}/json") or call in ("volumes/{name}", "networks/{id}"):
        s = set()
        for x in v.values():
            keys(x, "", s)
        return s
    if isinstance(v, list):
        s = set()
        for x in v:
            keys(x, "", s)
        return s
    return keys(v)


def check(ok, msg):
    global FAILED
    print(("PASS: " if ok else "FAIL: ") + msg)
    FAILED |= 0 if ok else 1


NEEDED = {
    "containers/json": ["Id", "Names", "Image", "ImageID", "Labels", "State"],
    "containers/{id}/json": ["Name", "Created", "Image", "Config.Image", "Config.Labels", "Config.Env",
                             "State.Status", "HostConfig.RestartPolicy.Name",
                             "HostConfig.RestartPolicy.MaximumRetryCount", "HostConfig.NetworkMode",
                             "HostConfig.Binds", "HostConfig.PortBindings", "Mounts[].Type", "Mounts[].Source",
                             "Mounts[].Destination", "Mounts[].RW", "Mounts[].Propagation",
                             "NetworkSettings.Networks.*.IPAMConfig", "NetworkSettings.Networks.*.Aliases",
                             "NetworkSettings.Networks.*.DriverOpts", "NetworkSettings.Ports"],
    "volumes/{name}": ["Name", "Driver", "Scope", "CreatedAt", "Labels", "Options"],
    "networks/{id}": ["Id", "Name", "Driver", "Scope", "Internal", "Attachable", "EnableIPv6",
                      "IPAM.Config[].Subnet", "IPAM.Config[].Gateway", "Options", "Labels"],
    "images/{id}/json": ["Id", "RepoTags", "RepoDigests", "Created", "Size"],
    "info": ["ID", "Name", "DockerRootDir", "Driver", "DriverStatus", "ServerVersion"],
    "version": ["Version", "ApiVersion", "MinAPIVersion"],
}

targets = {}
for a in sys.argv[1:]:
    name, url = a.split("=", 1)
    base, _, ver = url.partition("@")
    targets[name] = collect(base + (f"/v{ver}" if ver else ""))
CALLS = ["version", "info", "containers/json", "containers/{id}/json", "volumes/{name}", "networks/{id}",
         "images/json", "images/{id}/json"]
names = list(targets)
for n in names:
    d = targets[n]
    v = d["version"]; i = d["info"]
    st = dict((k, x) for k, x in (i.get("DriverStatus") or []))
    store = "containerd" if st.get("driver-type") == "io.containerd.snapshotter.v1" else "classic (" + i["Driver"] + ")"
    print(f"== {n}: engine {v['Version']} ApiVersion={v['ApiVersion']} MinAPIVersion={v['MinAPIVersion']} "
          f"Driver={i['Driver']} image store={store} DockerRootDir={i['DockerRootDir']}")
    for call, paths in NEEDED.items():
        ks = keyset(d, call)
        miss = [p for p in paths if p not in ks]
        check(not miss, f"{n}: {call} has the fields the inventory needs" + (f" (missing: {miss})" if miss else ""))
    for cname, c in sorted(d["containers/{id}/json"].items()):
        lab = c["Config"]["Labels"] or {}
        img = d["images/{id}/json"].get(c["Image"], {})
        h = (c["State"].get("Health") or {}).get("Status", "")
        print(f"  {cname}: compose project={lab.get('com.docker.compose.project', '-')} "
              f"compose version={lab.get('com.docker.compose.version', '-')} health={h or '-'} "
              f"restart={c['HostConfig']['RestartPolicy']['Name']} mounts={[m['Type'] for m in c['Mounts']]} "
              f"HostConfig.Binds={len(c['HostConfig'].get('Binds') or [])} HostConfig.Mounts={len(c['HostConfig'].get('Mounts') or [])} "
              f"ImageManifestDescriptor={'ImageManifestDescriptor' in c} "
              f"image Identity={'Identity' in img} RepoDigests={len(img.get('RepoDigests') or [])} "
              f"GraphDriver={'GraphDriver' in c} Storage={'Storage' in c} "
              f"image Id==RepoDigests digest={img.get('Id') in [r.split('@')[-1] for r in img.get('RepoDigests') or []]}")
    for nname, nw in sorted(d["networks/{id}"].items()):
        print(f"  network {nname}: IPAM.Config={(nw.get('IPAM') or {}).get('Config')}")
for a, b in zip(names, names[1:]):
    print(f"== key differences {a} vs {b}")
    for call in CALLS:
        ka, kb = keyset(targets[a], call), keyset(targets[b], call)
        if call == "info":   # info is large; compare top level only
            ka = {k for k in ka if "." not in k}; kb = {k for k in kb if "." not in k}
        for k in sorted(ka - kb): print(f"  only {a}: {call}: {k}")
        for k in sorted(kb - ka): print(f"  only {b}: {call}: {k}")
sys.exit(FAILED)
