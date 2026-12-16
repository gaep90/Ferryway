package migration

import (
	"context"
	"net/netip"
	"slices"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/client"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/restore"
)

// network.address_probe (arrival node, switch step address_probe; agent design point 6,
// P23): Docker cannot see a fixed address in use on another node (spikes/phase2 M2), so
// after the old node's stop and before the arrival start a service container with NET_RAW
// only joins the macvlan or ipvlan L2 network (taking one address from its IPAM range while
// it runs) and runs duplicate address detection for each fixed IPv4 address. An answer is
// reported; the central rolls back without any create.

func validateProbe(op *agentv1.Operation) error {
	p := op.GetNetworkAddressProbe()
	if p == nil {
		return invalid("network.address_probe parameters missing")
	}
	if !restore.ObjectNamePattern.MatchString(p.GetNetwork()) || predefinedNetworks[p.GetNetwork()] {
		return invalid("invalid network")
	}
	if len(p.GetIpv4()) == 0 || len(p.GetIpv4()) > maxAddresses {
		return invalid("addresses missing or more than 64")
	}
	for _, s := range p.GetIpv4() {
		if a, err := netip.ParseAddr(s); err != nil || !a.Is4() {
			return invalid("invalid IPv4 address")
		}
	}
	return nil
}

func runProbe(ctx context.Context, o *Ops, op *restore.Op, p *agentv1.Operation) (*agentv1.OperationResult, error) {
	params := p.GetNetworkAddressProbe()
	res := &agentv1.NetworkAddressProbeResult{}
	out := &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_NetworkAddressProbe{NetworkAddressProbe: res}}
	n, err := o.API.NetworkInspect(ctx, params.GetNetwork(), client.NetworkInspectOptions{})
	if cerrdefs.IsNotFound(err) {
		return out, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_NETWORK_MISSING, params.GetNetwork())
	}
	if err != nil {
		return out, dockerFail("network_inspect", err)
	}
	switch n.Network.Driver {
	case "macvlan":
	case "ipvlan":
		if m := n.Network.Options["ipvlan_mode"]; m == "l3" || m == "l3s" {
			return out, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_NOT_PROBEABLE, params.GetNetwork())
		}
	default:
		return out, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_NOT_PROBEABLE, params.GetNetwork())
	}
	op.Progress("probe", -1)
	addrs := slices.Clone(params.GetIpv4())
	hr, err := o.runHelper(ctx, op, &svcSpec{opID: op.ID(), caps: []string{"NET_RAW"}, network: params.GetNetwork(),
		req: &Request{Action: ActionARP, IPv4: addrs, Tries: 2}, timeout: bounded(params.GetTimeoutS(), defaultProbe, maxProbe)})
	if err != nil {
		return out, err
	}
	if hr.Error != "" {
		return out, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_HELPER, hr.Error)
	}
	answered := 0
	for _, a := range hr.Answers {
		res.Answers = append(res.Answers, &agentv1.AddressProbeAnswer{Ipv4: a.IPv4, Answered: a.Answered, Mac: a.MAC})
		if a.Answered {
			answered++
			op.Logf(agentv1.LogLevel_LOG_LEVEL_WARN, "%s answers on %s", a.IPv4, params.GetNetwork())
		}
	}
	op.Logf(agentv1.LogLevel_LOG_LEVEL_INFO, "probed %d addresses on %s: %d answer", len(res.Answers), params.GetNetwork(), answered)
	return out, nil
}
