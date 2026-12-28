package migration

import (
	"maps"
	"net/netip"
	"slices"
	"strconv"
	"strings"

	"github.com/moby/moby/api/types/network"
	"google.golang.org/protobuf/proto"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/restore"
)

// Networks on the arrival node (agent design point 5, spikes/phase2 M2): same name with other
// settings is a conflict, other labels only are reported, a pool overlapping another
// network's is refused by the Engine ("Pool overlaps"), a macvlan/ipvlan parent must exist
// (a dotted parent <base>.<vlan> is created by Docker when the base exists: "802.1Q trunk
// bridge mode", https://docs.docker.com/engine/network/drivers/macvlan/), and a macvlan and an
// ipvlan cannot share a parent with a running container on each (M2: "device or resource busy").

// splitVLAN splits a parent the Engine can create by itself: "<base>.<vlan id>", one dot only
// (it refuses any other: "required interface name format is: name.vlan_id", 28.0.4, 29.10.0).
func splitVLAN(parent string) (base, vlan string, ok bool) {
	base, vlan, ok = strings.Cut(parent, ".")
	id, err := strconv.ParseUint(vlan, 10, 16)
	if !ok || base == "" || err != nil || id < 1 || id > 4094 {
		return "", "", false
	}
	return base, vlan, true
}

// withParent applies the user's interface choice to a spec, keeping the VLAN suffix (override
// enp3s0 on parent eth0.50 gives enp3s0.50). An interface that is a VLAN already (enp3s0.50,
// vlan50) is the parent as it is: a second suffix would be a VLAN inside the VLAN. A spec
// without a parent is unchanged.
func withParent(spec *agentv1.RestoreNetworkCreateParams, override string, view *HostView) *agentv1.RestoreNetworkCreateParams {
	out := proto.Clone(spec).(*agentv1.RestoreNetworkCreateParams)
	parent := out.GetOptions()["parent"]
	if override == "" || parent == "" {
		return out
	}
	if _, vlan, ok := splitVLAN(parent); ok && !strings.HasSuffix(override, "."+vlan) && !isVLAN(view, override) {
		override += "." + vlan
	}
	opts := maps.Clone(out.GetOptions())
	opts["parent"] = override
	out.Options = opts
	return out
}

// isVLAN: the interface is a VLAN link of this node.
func isVLAN(view *HostView, name string) bool {
	return view != nil && slices.ContainsFunc(view.Interfaces, func(i Iface) bool { return i.Name == name && i.DevType == "vlan" })
}

func isL2Driver(d string) bool { return d == "macvlan" || d == "ipvlan" }

// otherDriver is the driver that cannot share a parent with d.
func otherDriver(d string) string {
	if d == "macvlan" {
		return "ipvlan"
	}
	return "macvlan"
}

// networkState computes the facts of one network to create or reuse. existing are the node's
// networks; busy names the networks with a running container attached.
func networkState(chk *agentv1.MigrationNetworkCheck, existing []network.Inspect, view *HostView, busy map[string]bool) *agentv1.MigrationNetworkState {
	spec := withParent(chk.GetSpec(), chk.GetParentOverride(), view)
	st := &agentv1.MigrationNetworkState{Name: spec.GetName(), AddressesProbeable: probeable(spec, chk)}
	driver := spec.GetDriver()
	if driver == "" {
		driver = "bridge"
	}
	var found *network.Inspect
	for i := range existing {
		if existing[i].Name == spec.GetName() {
			found = &existing[i]
		}
	}
	switch {
	case found != nil:
		if d := restore.NetworkDifferences(*found, spec); len(d) > 0 {
			st.Status, st.Differences = agentv1.MigrationNetworkStatus_MIGRATION_NETWORK_STATUS_CONFLICT, d
		} else if !maps.Equal(nonNil(found.Labels), nonNil(spec.GetLabels())) {
			st.Status = agentv1.MigrationNetworkStatus_MIGRATION_NETWORK_STATUS_LABELS_DIFFER
		} else {
			st.Status = agentv1.MigrationNetworkStatus_MIGRATION_NETWORK_STATUS_SAME
		}
	default:
		st.Status = agentv1.MigrationNetworkStatus_MIGRATION_NETWORK_STATUS_ABSENT
		if other := overlapping(spec, existing); other != "" {
			st.Status, st.OverlapsWith = agentv1.MigrationNetworkStatus_MIGRATION_NETWORK_STATUS_SUBNET_OVERLAP, other
		}
	}
	st.ParentStatus = agentv1.MigrationParentStatus_MIGRATION_PARENT_STATUS_NOT_APPLICABLE
	parent := spec.GetOptions()["parent"]
	if !isL2Driver(driver) || parent == "" {
		return st
	}
	st.Parent = parent
	have := map[string]bool{}
	if view != nil && view.SysOK {
		for _, i := range view.Interfaces {
			have[i.Name] = true
		}
	}
	base, _, dotted := splitVLAN(parent)
	switch {
	case have[parent]:
		st.ParentStatus = agentv1.MigrationParentStatus_MIGRATION_PARENT_STATUS_PRESENT
	case dotted && have[base]:
		st.ParentStatus = agentv1.MigrationParentStatus_MIGRATION_PARENT_STATUS_VLAN_CREATED
	default:
		// Missing, or the interfaces could not be read: never assumed present.
		st.ParentStatus = agentv1.MigrationParentStatus_MIGRATION_PARENT_STATUS_MISSING
		return st
	}
	for _, n := range existing {
		if n.Name == spec.GetName() || n.Driver != otherDriver(driver) || n.Options["parent"] != parent {
			continue
		}
		if busy[n.Name] {
			st.ParentStatus = agentv1.MigrationParentStatus_MIGRATION_PARENT_STATUS_BUSY
			break
		}
		st.ParentStatus = agentv1.MigrationParentStatus_MIGRATION_PARENT_STATUS_SHARED_IDLE
	}
	return st
}

// probeable: the fixed addresses can be checked with ARP (not ipvlan L3, not IPv6 only).
func probeable(spec *agentv1.RestoreNetworkCreateParams, chk *agentv1.MigrationNetworkCheck) bool {
	if spec.GetDriver() == "ipvlan" {
		switch spec.GetOptions()["ipvlan_mode"] {
		case "l3", "l3s":
			return false
		}
	}
	return !(len(chk.GetFixedIpv4()) == 0 && len(chk.GetFixedIpv6()) > 0)
}

// overlapping names another network whose pool overlaps one of the spec's pools.
func overlapping(spec *agentv1.RestoreNetworkCreateParams, existing []network.Inspect) string {
	var mine []netip.Prefix
	for _, p := range spec.GetIpam() {
		if pr, err := netip.ParsePrefix(p.GetSubnet()); err == nil {
			mine = append(mine, pr.Masked())
		}
	}
	names := make([]string, 0, len(existing))
	byName := map[string]network.Inspect{}
	for _, n := range existing {
		names = append(names, n.Name)
		byName[n.Name] = n
	}
	slices.Sort(names)
	for _, name := range names {
		if name == spec.GetName() {
			continue
		}
		for _, c := range byName[name].IPAM.Config {
			if !c.Subnet.IsValid() {
				continue
			}
			for _, m := range mine {
				if m.Overlaps(c.Subnet.Masked()) {
					return name
				}
			}
		}
	}
	return ""
}

func nonNil(m map[string]string) map[string]string {
	if m == nil {
		return map[string]string{}
	}
	return m
}
