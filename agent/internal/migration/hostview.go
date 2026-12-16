package migration

import (
	"bufio"
	"bytes"
	"encoding/hex"
	"errors"
	"net/netip"
	"slices"
	"strconv"
	"strings"
)

// Parsers of the host's network view (proc(5): /proc/net/tcp, /proc/net/udp and their
// IPv6 forms, /proc/net/fib_trie, /proc/net/if_inet6; read at /host/proc/1/net, spikes/
// phase2 M1). Pure functions, tested on recorded samples.

// TCP state 0A is LISTEN; a bound UDP socket shows state 07 (TCP_CLOSE numbering).
const (
	tcpListen = "0A"
	udpBound  = "07"
)

// ParseProcNet returns the listening sockets of a /proc/net/{tcp,tcp6,udp,udp6} file.
func ParseProcNet(b []byte, proto string) ([]Listener, error) {
	var out []Listener
	sc := bufio.NewScanner(bytes.NewReader(b))
	sc.Buffer(make([]byte, 64<<10), 1<<20)
	first := true
	for sc.Scan() {
		f := strings.Fields(sc.Text())
		if first {
			first = false
			if len(f) == 0 || f[0] != "sl" {
				return nil, errors.New("unexpected header")
			}
			continue
		}
		if len(f) < 4 {
			continue
		}
		want := tcpListen
		if proto == "udp" {
			want = udpBound
		}
		if f[3] != want {
			continue
		}
		addr, port, err := parseHexAddrPort(f[1])
		if err != nil {
			return nil, err
		}
		out = append(out, Listener{Proto: proto, Addr: addr.String(), Port: port})
	}
	return out, sc.Err()
}

// parseHexAddrPort reads "0100007F:1F90" (IPv4) or 32 hex digits (IPv6): the address is
// written as host-order 32-bit words.
func parseHexAddrPort(s string) (netip.Addr, uint16, error) {
	a, p, ok := strings.Cut(s, ":")
	if !ok {
		return netip.Addr{}, 0, errors.New("address")
	}
	port, err := strconv.ParseUint(p, 16, 16)
	if err != nil {
		return netip.Addr{}, 0, err
	}
	raw, err := hex.DecodeString(a)
	if err != nil || (len(raw) != 4 && len(raw) != 16) {
		return netip.Addr{}, 0, errors.New("address")
	}
	for i := 0; i < len(raw); i += 4 { // little-endian words on every Linux the agent runs on
		raw[i], raw[i+1], raw[i+2], raw[i+3] = raw[i+3], raw[i+2], raw[i+1], raw[i]
	}
	addr, _ := netip.AddrFromSlice(raw)
	return addr.Unmap(), uint16(port), nil
}

// ParseFibTrie returns the local IPv4 addresses of /proc/net/fib_trie: a "|-- <addr>" leaf
// followed by a "/32 host LOCAL" route.
func ParseFibTrie(b []byte) []netip.Addr {
	var out []netip.Addr
	var last netip.Addr
	for _, line := range strings.Split(string(b), "\n") {
		t := strings.TrimSpace(line)
		if rest, ok := strings.CutPrefix(t, "|-- "); ok {
			last, _ = netip.ParseAddr(strings.TrimSpace(rest))
			continue
		}
		if strings.HasPrefix(t, "+--") {
			last = netip.Addr{}
			continue
		}
		if last.IsValid() && strings.HasPrefix(t, "/32 host LOCAL") && !slices.Contains(out, last) {
			out = append(out, last)
		}
	}
	return out
}

// ParseIfInet6 returns the addresses of /proc/net/if_inet6 (first field, 32 hex digits).
func ParseIfInet6(b []byte) []netip.Addr {
	var out []netip.Addr
	for _, line := range strings.Split(string(b), "\n") {
		f := strings.Fields(line)
		if len(f) == 0 || len(f[0]) != 32 {
			continue
		}
		raw, err := hex.DecodeString(f[0])
		if err != nil {
			continue
		}
		a, _ := netip.AddrFromSlice(raw)
		if !slices.Contains(out, a) {
			out = append(out, a)
		}
	}
	return out
}

// candidateInterfaces are the interfaces a user may choose as a macvlan or ipvlan parent:
// not the loopback, Docker's bridges and veth ends, nor the macvlan/ipvlan links.
func candidateInterfaces(ifs []Iface) []string {
	var out []string
	for _, i := range ifs {
		switch {
		case i.Name == "lo", i.Name == "docker0", strings.HasPrefix(i.Name, "br-"), strings.HasPrefix(i.Name, "veth"):
			continue
		case i.DevType == "bridge", i.DevType == "macvlan", i.DevType == "ipvlan", i.DevType == "veth":
			continue
		}
		out = append(out, i.Name)
	}
	slices.Sort(out)
	return out
}
