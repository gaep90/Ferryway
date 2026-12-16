//go:build linux

package migration

import (
	"bytes"
	"encoding/binary"
	"errors"
	"net"
	"net/netip"
	"time"

	"golang.org/x/sys/unix"
)

// probeARP runs IPv4 duplicate address detection (RFC 5227 "ARP probe": sender IP 0.0.0.0,
// what "arping -D" sends; spikes/phase2 M2) on the probe container's only interface, for
// every target at once: tries requests one interval apart, then a wait. A Linux host that
// owns the address answers a probe with a reply (net/ipv4/arp.c, the duplicate address
// detection case). Any ARP packet whose sender address is a target, from another MAC,
// counts as an answer. Needs CAP_NET_RAW (packet socket, packet(7)).
func probeARP(targets []netip.Addr, tries int, interval, wait time.Duration) (map[netip.Addr]string, error) {
	ifi, err := probeInterface()
	if err != nil {
		return nil, err
	}
	proto := htons(unix.ETH_P_ARP)
	fd, err := unix.Socket(unix.AF_PACKET, unix.SOCK_DGRAM|unix.SOCK_CLOEXEC, int(proto))
	if err != nil {
		return nil, errors.New("packet socket")
	}
	defer unix.Close(fd)
	if err := unix.Bind(fd, &unix.SockaddrLinklayer{Protocol: proto, Ifindex: ifi.Index}); err != nil {
		return nil, errors.New("bind")
	}
	tv := unix.NsecToTimeval((100 * time.Millisecond).Nanoseconds())
	if err := unix.SetsockoptTimeval(fd, unix.SOL_SOCKET, unix.SO_RCVTIMEO, &tv); err != nil {
		return nil, errors.New("timeout")
	}
	bcast := &unix.SockaddrLinklayer{Protocol: proto, Ifindex: ifi.Index, Halen: 6}
	copy(bcast.Addr[:], []byte{0xff, 0xff, 0xff, 0xff, 0xff, 0xff})
	want := map[netip.Addr]bool{}
	for _, t := range targets {
		want[t] = true
	}
	found := map[netip.Addr]string{}
	buf := make([]byte, 1500)
	listen := func(until time.Time) {
		for time.Now().Before(until) {
			n, _, err := unix.Recvfrom(fd, buf, 0)
			if err != nil {
				continue // timeout tick
			}
			if sip, sha, ok := parseARP(buf[:n]); ok && want[sip] && !bytes.Equal(sha, ifi.HardwareAddr) {
				if _, dup := found[sip]; !dup {
					found[sip] = net.HardwareAddr(sha).String()
				}
			}
		}
	}
	for i := 0; i < tries; i++ {
		for _, t := range targets {
			if _, ok := found[t]; ok {
				continue
			}
			if err := unix.Sendto(fd, arpProbePacket(ifi.HardwareAddr, t), 0, bcast); err != nil {
				return nil, errors.New("send")
			}
		}
		listen(time.Now().Add(interval))
	}
	listen(time.Now().Add(wait))
	return found, nil
}

// probeInterface is the probe container's interface on the probed network: the only one up
// with a hardware address, loopback excluded.
func probeInterface() (*net.Interface, error) {
	ifs, err := net.Interfaces()
	if err != nil {
		return nil, errors.New("interfaces")
	}
	for i := range ifs {
		f := ifs[i]
		if f.Flags&net.FlagLoopback == 0 && f.Flags&net.FlagUp != 0 && len(f.HardwareAddr) == 6 {
			return &f, nil
		}
	}
	return nil, errors.New("no interface")
}

func htons(v uint16) uint16 { return v<<8 | v>>8 }

// arpProbePacket builds the ARP payload (the kernel adds the Ethernet header): request,
// sender MAC ours, sender IP 0.0.0.0, target MAC zero, target IP t.
func arpProbePacket(mac net.HardwareAddr, t netip.Addr) []byte {
	p := make([]byte, 28)
	binary.BigEndian.PutUint16(p[0:], 1)      // Ethernet
	binary.BigEndian.PutUint16(p[2:], 0x0800) // IPv4
	p[4], p[5] = 6, 4
	binary.BigEndian.PutUint16(p[6:], 1) // request
	copy(p[8:14], mac)
	// p[14:18] sender IP 0.0.0.0; p[18:24] target MAC zero
	a := t.As4()
	copy(p[24:28], a[:])
	return p
}

// parseARP returns the sender IP and MAC of an Ethernet/IPv4 ARP packet.
func parseARP(p []byte) (netip.Addr, []byte, bool) {
	if len(p) < 28 || binary.BigEndian.Uint16(p[0:]) != 1 || binary.BigEndian.Uint16(p[2:]) != 0x0800 || p[4] != 6 || p[5] != 4 {
		return netip.Addr{}, nil, false
	}
	sip := netip.AddrFrom4([4]byte(p[14:18]))
	if sip.IsUnspecified() {
		return netip.Addr{}, nil, false // another prober, not an owner
	}
	return sip, p[8:14], true
}
