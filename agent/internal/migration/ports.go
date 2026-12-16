package migration

import (
	"net/netip"
	"strconv"
	"strings"

	"github.com/moby/moby/api/types/container"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// Published ports on the arrival node (agent design points 1 and 2, spikes/phase2 M1).
// Two sources, compared by protocol, port and address overlap: the host's listeners
// (/host/proc/1/net: Docker's published ports with or without the userland proxy, host
// processes, host-network containers) and the PortBindings of the node's containers. A
// wildcard (0.0.0.0, ::, or an empty host IP: "0.0.0.0 means any IPv4 or IPv6 address",
// https://docs.docker.com/engine/network/port-publishing/) overlaps every address; a
// specific address overlaps itself and the wildcards. A different protocol never overlaps.

type portUse struct {
	proto string
	addr  netip.Addr // invalid: wildcard
	lo    uint16
	hi    uint16
}

func wildcard(a netip.Addr) bool { return !a.IsValid() || a.IsUnspecified() }

func (a portUse) overlaps(b portUse) bool {
	if a.proto != b.proto || a.hi < b.lo || b.hi < a.lo {
		return false
	}
	return wildcard(a.addr) || wildcard(b.addr) || a.addr.Unmap() == b.addr.Unmap()
}

func protoOf(p string) string {
	if p == "" {
		return "tcp"
	}
	return strings.ToLower(p)
}

// wantedUse is the use of a published port of the definition (host_port 0: random, not checked).
func wantedUse(p *agentv1.PublishedPort) (portUse, bool) {
	if p.GetHostPort() == 0 || p.GetHostPort() > 65535 {
		return portUse{}, false
	}
	u := portUse{proto: protoOf(p.GetProtocol()), lo: uint16(p.GetHostPort()), hi: uint16(p.GetHostPort())}
	if ip := p.GetHostIp(); ip != "" {
		a, err := netip.ParseAddr(ip)
		if err != nil {
			return portUse{}, false
		}
		u.addr = a
	}
	return u, true
}

// bindingUses lists the host ports a container declares (HostConfig.PortBindings: also for a
// stopped or created container; NetworkSettings.Ports is empty then, M1).
func bindingUses(c container.InspectResponse) []portUse {
	if c.HostConfig == nil {
		return nil
	}
	var out []portUse
	for port, bs := range c.HostConfig.PortBindings {
		for _, b := range bs {
			lo, hi, ok := portRange(b.HostPort)
			if !ok {
				continue
			}
			out = append(out, portUse{proto: string(port.Proto()), addr: b.HostIP, lo: lo, hi: hi})
		}
	}
	return out
}

func portRange(s string) (uint16, uint16, bool) {
	a, b, isRange := strings.Cut(s, "-")
	lo, err := strconv.ParseUint(a, 10, 16)
	if err != nil || lo == 0 {
		return 0, 0, false
	}
	hi := lo
	if isRange {
		if hi, err = strconv.ParseUint(b, 10, 16); err != nil || hi < lo {
			return 0, 0, false
		}
	}
	return uint16(lo), uint16(hi), true
}

func listenerUses(v *HostView) []portUse {
	var out []portUse
	for _, l := range v.Listeners {
		a, err := netip.ParseAddr(l.Addr)
		if err != nil {
			continue
		}
		out = append(out, portUse{proto: l.Proto, addr: a, lo: l.Port, hi: l.Port})
	}
	return out
}

// portStates decides the holder of every wanted port. Order: a missing specific address, a
// running container, a host listener, a stopped container that comes back at a reboot
// (policy always or on-failure, M3), another stopped one, the host view unreadable (never
// reported free), else free.
func portStates(ports []*agentv1.PublishedPort, view *HostView, containers []container.InspectResponse) []*agentv1.MigrationPortState {
	local := map[netip.Addr]bool{}
	viewOK := view != nil && view.NetOK
	var listeners []portUse
	if viewOK {
		for _, s := range view.Local {
			if a, err := netip.ParseAddr(s); err == nil {
				local[a.Unmap()] = true
			}
		}
		listeners = listenerUses(view)
	}
	var out []*agentv1.MigrationPortState
	for _, p := range ports {
		st := &agentv1.MigrationPortState{Port: p, Holder: agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_NONE}
		out = append(out, st)
		want, ok := wantedUse(p)
		if !ok {
			continue
		}
		if !wildcard(want.addr) && viewOK && !local[want.addr.Unmap()] {
			st.Holder = agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_ADDRESS_MISSING
			continue
		}
		rank := 0 // 4 running, 3 listener, 2 restarts, 1 stopped
		for _, c := range containers {
			for _, u := range bindingUses(c) {
				if !u.overlaps(want) {
					continue
				}
				r, h := 1, agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_CONTAINER_STOPPED
				switch {
				case running(c):
					r, h = 4, agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_CONTAINER_RUNNING
				case comesBack(c):
					r, h = 2, agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_CONTAINER_RESTARTS
				}
				if r > rank {
					rank, st.Holder, st.Container = r, h, ctrName(c)
				}
			}
		}
		if rank < 3 {
			for _, l := range listeners {
				if l.overlaps(want) {
					rank, st.Holder, st.Container = 3, agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_LISTENER, ""
					break
				}
			}
		}
		if rank == 0 && !viewOK {
			st.Holder = agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_NOT_AVAILABLE
		}
	}
	return out
}

// comesBack: a stopped container that the Engine starts again at a node restart (policy
// always; on-failure after a non-zero exit, which a "docker stop" past its timeout gives,
// spikes/phase2 M3). Owner question 31: both red.
func comesBack(c container.InspectResponse) bool {
	if c.HostConfig == nil {
		return false
	}
	switch c.HostConfig.RestartPolicy.Name {
	case container.RestartPolicyAlways, container.RestartPolicyOnFailure:
		return true
	}
	return false
}
