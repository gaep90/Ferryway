package restore

import (
	"context"
	"maps"
	"net/netip"
	"regexp"
	"slices"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/network"
	"github.com/moby/moby/client"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// Drivers a restore may create (single Docker hosts; Swarm overlay is out of scope).
var networkDrivers = map[string]bool{"bridge": true, "macvlan": true, "ipvlan": true}

// predefined networks are never created.
var predefinedNetworks = map[string]bool{"bridge": true, "host": true, "none": true, "default": true}

var interfacePattern = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_.@-]{0,14}$`)

func netDriver(d string) string {
	if d == "" {
		return "bridge"
	}
	return d
}

func validateNetworkCreate(op *agentv1.Operation) error {
	p := op.GetRestoreNetworkCreate()
	if p == nil {
		return invalid("restore.network.create parameters missing")
	}
	if !objectNamePattern.MatchString(p.GetName()) || predefinedNetworks[p.GetName()] {
		return invalid("invalid network name")
	}
	if !networkDrivers[netDriver(p.GetDriver())] {
		return invalid("unsupported network driver")
	}
	if d := p.GetIpamDriver(); d != "" && !driverPattern.MatchString(d) {
		return invalid("invalid ipam driver")
	}
	if err := validMap("network options", p.GetOptions(), optionKeyPattern); err != nil {
		return err
	}
	if err := validMap("labels", p.GetLabels(), labelKeyPattern); err != nil {
		return err
	}
	if parent, ok := p.GetOptions()["parent"]; ok && !interfacePattern.MatchString(parent) {
		return invalid("invalid parent interface")
	}
	if len(p.GetIpam()) > 16 {
		return invalid("too many ipam pools")
	}
	for _, pool := range p.GetIpam() {
		subnet, err := netip.ParsePrefix(pool.GetSubnet())
		if err != nil {
			return invalid("invalid subnet")
		}
		if g := pool.GetGateway(); g != "" {
			ip, err := netip.ParseAddr(g)
			if err != nil || !subnet.Contains(ip) {
				return invalid("invalid gateway")
			}
		}
		if rg := pool.GetIpRange(); rg != "" {
			r, err := netip.ParsePrefix(rg)
			if err != nil || !subnet.Contains(r.Addr()) || r.Bits() < subnet.Bits() {
				return invalid("invalid ip range")
			}
		}
		if len(pool.GetAuxAddresses()) > 64 {
			return invalid("too many auxiliary addresses")
		}
		for k, v := range pool.GetAuxAddresses() {
			ip, err := netip.ParseAddr(v)
			if !auxNamePattern.MatchString(k) || err != nil || !subnet.Contains(ip) {
				return invalid("invalid auxiliary address")
			}
		}
	}
	return nil
}

// auxNamePattern: the names of IPAM auxiliary addresses (Compose aux_addresses keys).
var auxNamePattern = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}$`)

func runNetworkCreate(ctx context.Context, e *Executor, r *run, op *agentv1.Operation) (*agentv1.OperationResult, error) {
	p := op.GetRestoreNetworkCreate()
	res := &agentv1.RestoreNetworkCreateResult{}
	out := &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_RestoreNetworkCreate{RestoreNetworkCreate: res}}
	r.progress("network.create", -1)
	cur, err := e.API.NetworkInspect(ctx, p.GetName(), client.NetworkInspectOptions{})
	switch {
	case cerrdefs.IsNotFound(err):
		opts := client.NetworkCreateOptions{
			Driver: netDriver(p.GetDriver()), Internal: p.GetInternal(), Attachable: p.GetAttachable(),
			Options: p.GetOptions(), Labels: p.GetLabels(),
		}
		if p.GetEnableIpv6() {
			v6 := true
			opts.EnableIPv6 = &v6
		}
		if p.EnableIpv4 != nil { // phase 2: sent only to an agent that announces it (P25)
			v4 := p.GetEnableIpv4()
			opts.EnableIPv4 = &v4
		}
		if len(p.GetIpam()) > 0 || p.GetIpamDriver() != "" {
			opts.IPAM = &network.IPAM{Driver: p.GetIpamDriver()}
			for _, pool := range p.GetIpam() {
				cfg := network.IPAMConfig{Subnet: netip.MustParsePrefix(pool.GetSubnet())}
				if g := pool.GetGateway(); g != "" { // never invented when absent (K8)
					cfg.Gateway = netip.MustParseAddr(g)
				}
				if rg := pool.GetIpRange(); rg != "" {
					cfg.IPRange = netip.MustParsePrefix(rg)
				}
				for k, v := range pool.GetAuxAddresses() {
					if cfg.AuxAddress == nil {
						cfg.AuxAddress = map[string]netip.Addr{}
					}
					cfg.AuxAddress[k] = netip.MustParseAddr(v)
				}
				opts.IPAM.Config = append(opts.IPAM.Config, cfg)
			}
		}
		made, err := e.API.NetworkCreate(ctx, p.GetName(), opts)
		if err != nil {
			if cerrdefs.IsConflict(err) || cerrdefs.IsAlreadyExists(err) {
				return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_CONFLICT, "network: "+p.GetName())
			}
			return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_DOCKER, "network_create: "+p.GetName())
		}
		res.Created = true
		if err := e.recordNetwork(made.ID); err != nil {
			// Only the removal of leftovers needs the record: without it the network stays.
			e.log().Warn("created network not recorded", "operation_id", r.id, "network", p.GetName(), "error", err.Error())
		}
		return out, nil
	case err != nil:
		return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_DOCKER, "network_inspect: "+p.GetName())
	}
	res.Differences = networkDifferences(cur.Network, p)
	if len(res.Differences) > 0 {
		return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_CONFLICT, "network: "+p.GetName())
	}
	res.Existed = true
	res.LabelsDiffer = !maps.Equal(nonNilMap(cur.Network.Labels), nonNilMap(p.GetLabels()))
	return out, nil
}

// ipamDriver names the default IPAM driver as the engine reports it.
func ipamDriver(s string) string {
	if s == "" {
		return "default"
	}
	return s
}

// networkDifferences names the settings of an existing network that differ from the
// wanted ones (migration check "same name, other settings" of the specification).
// Options and gateways are compared only where the central gives them: the engine
// reports a gateway it chose itself (spikes/stage4 K8). Labels are not a conflict: an
// existing network with other labels (one made by hand, without Compose's) is reported
// with labels_differ, as for volumes, and the central decides.
func networkDifferences(n network.Inspect, p *agentv1.RestoreNetworkCreateParams) []string {
	var d []string
	if n.Driver != netDriver(p.GetDriver()) {
		d = append(d, "driver")
	}
	if n.Internal != p.GetInternal() {
		d = append(d, "internal")
	}
	if n.EnableIPv6 != p.GetEnableIpv6() {
		d = append(d, "enable_ipv6")
	}
	if p.EnableIpv4 != nil && n.EnableIPv4 != p.GetEnableIpv4() {
		d = append(d, "enable_ipv4")
	}
	if n.Attachable != p.GetAttachable() {
		d = append(d, "attachable")
	}
	if ipamDriver(n.IPAM.Driver) != ipamDriver(p.GetIpamDriver()) {
		d = append(d, "ipam_driver")
	}
	for k, v := range p.GetOptions() {
		if n.Options[k] != v {
			d = append(d, "options")
			break
		}
	}
	if len(p.GetIpam()) > 0 {
		var have []network.IPAMConfig
		have = append(have, n.IPAM.Config...)
		if len(have) != len(p.GetIpam()) {
			d = append(d, "ipam")
		} else {
			for _, pool := range p.GetIpam() {
				ok := slices.ContainsFunc(have, func(c network.IPAMConfig) bool {
					if c.Subnet.String() != netip.MustParsePrefix(pool.GetSubnet()).String() {
						return false
					}
					if g := pool.GetGateway(); g != "" && c.Gateway.String() != netip.MustParseAddr(g).String() {
						return false
					}
					if rg := pool.GetIpRange(); rg != "" && c.IPRange.String() != netip.MustParsePrefix(rg).String() {
						return false
					}
					return sameAux(c.AuxAddress, pool.GetAuxAddresses())
				})
				if !ok {
					d = append(d, "ipam")
					break
				}
			}
		}
	}
	return d
}

// sameAux compares auxiliary addresses where the central gives them (an older central
// sends none: not compared).
func sameAux(have map[string]netip.Addr, want map[string]string) bool {
	if len(want) == 0 {
		return true
	}
	if len(have) != len(want) {
		return false
	}
	for k, v := range want {
		h, ok := have[k]
		if !ok || h != netip.MustParseAddr(v) {
			return false
		}
	}
	return true
}
