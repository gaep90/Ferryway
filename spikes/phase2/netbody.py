"""netbody.py create|norm < inspect.json: build a POST /networks/create body from a network
inspect document (the fields the specification lists: name, driver, options, subnet, gateway,
range, labels; plus internal, attachable, IPv4/IPv6 flags, IPAM driver and auxiliary
addresses), or print the inspect document without the per-daemon fields (for a diff)."""
import json
import sys

d = json.load(sys.stdin)
if sys.argv[1] == "create":
    body = {
        "Name": d["Name"], "Driver": d["Driver"], "Options": d.get("Options") or {},
        "Labels": d.get("Labels") or {}, "Internal": d["Internal"], "Attachable": d["Attachable"],
        "EnableIPv6": d["EnableIPv6"],
        "IPAM": {"Driver": d["IPAM"]["Driver"], "Options": d["IPAM"].get("Options") or {},
                 "Config": [{k: v for k, v in c.items() if k in ("Subnet", "IPRange", "Gateway", "AuxiliaryAddresses") and v}
                            for c in d["IPAM"].get("Config") or []]},
    }
    if "EnableIPv4" in d:
        body["EnableIPv4"] = d["EnableIPv4"]
    print(json.dumps(body))
else:
    for k in ("Id", "Created", "Containers"):
        d.pop(k, None)
    print(json.dumps(d, sort_keys=True, indent=1))
