package restore

import (
	"net/netip"
	"slices"
	"testing"

	"github.com/moby/moby/api/types/network"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// A copy made before phase 2 describes its networks without auxiliary addresses: an existing
// network that has some is still the same network (a restore of such a copy is not refused).
// Auxiliary addresses the central gives are compared.
func TestNetworkDifferencesAuxAddresses(t *testing.T) {
	var n network.Inspect
	n.Driver = "bridge"
	n.IPAM.Config = []network.IPAMConfig{{
		Subnet:     netip.MustParsePrefix("192.0.2.0/24"),
		AuxAddress: map[string]netip.Addr{"router": netip.MustParseAddr("192.0.2.5")},
	}}
	old := &agentv1.RestoreNetworkCreateParams{Ipam: []*agentv1.IpamPool{{Subnet: "192.0.2.0/24"}}}
	if d := networkDifferences(n, old); len(d) != 0 {
		t.Fatalf("a description without auxiliary addresses: differences %v", d)
	}
	same := &agentv1.RestoreNetworkCreateParams{Ipam: []*agentv1.IpamPool{{
		Subnet: "192.0.2.0/24", AuxAddresses: map[string]string{"router": "192.0.2.5"}}}}
	if d := networkDifferences(n, same); len(d) != 0 {
		t.Fatalf("the same auxiliary addresses: differences %v", d)
	}
	other := &agentv1.RestoreNetworkCreateParams{Ipam: []*agentv1.IpamPool{{
		Subnet: "192.0.2.0/24", AuxAddresses: map[string]string{"router": "192.0.2.6"}}}}
	if d := networkDifferences(n, other); !slices.Contains(d, "ipam") {
		t.Fatalf("other auxiliary addresses: differences %v, want ipam", d)
	}
}
