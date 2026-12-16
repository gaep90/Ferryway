package inventory

import (
	"net/netip"
	"testing"

	"github.com/moby/moby/api/types/network"
)

// Phase 2 (P25): the inventory carries the IPAM auxiliary addresses of a network.
func TestConvertNetworkAuxAddresses(t *testing.T) {
	n := network.Network{Name: "fw-lan", Driver: "macvlan", Options: map[string]string{"parent": "eth0"},
		IPAM: network.IPAM{Config: []network.IPAMConfig{{Subnet: netip.MustParsePrefix("192.0.2.0/24"),
			AuxAddress: map[string]netip.Addr{"router": netip.MustParseAddr("192.0.2.2")}}}}}
	got := ConvertNetwork(n).GetIpam()
	if len(got) != 1 || got[0].GetAuxAddresses()["router"] != "192.0.2.2" {
		t.Fatalf("got %v", got)
	}
}
