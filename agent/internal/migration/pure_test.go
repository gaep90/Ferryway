package migration

import (
	"archive/tar"
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/netip"
	"slices"
	"strings"
	"testing"

	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/network"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// Recorded shapes of proc(5) files (values invented: RFC 5737 / documentation addresses).
const procTCP = `  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 00000000:0050 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 1001 1 0000000000000000 100 0 0 10 0
   1: 0100007F:1F90 00000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 1002 1 0000000000000000 100 0 0 10 0
   2: 0A0200C0:A1B2 0B0200C0:0016 01 00000000:00000000 00:00000000 00000000     0        0 1003 1 0000000000000000 100 0 0 10 0
`

const procTCP6 = `  sl  local_address                         remote_address                        st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode
   0: 00000000000000000000000000000000:01BB 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 2001 1 0000000000000000 100 0 0 10 0
   1: 00000000000000000000000001000000:0016 00000000000000000000000000000000:0000 0A 00000000:00000000 00:00000000 00000000     0        0 2002 1 0000000000000000 100 0 0 10 0
`

const procUDP = `   sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode ref pointer drops
  100: 320200C0:0035 00000000:0000 07 00000000:00000000 00:00000000 00000000     0        0 3001 2 0000000000000000 0
`

const fibTrie = `Main:
  +-- 0.0.0.0/0 3 0 5
     |-- 0.0.0.0
        /0 universe UNICAST
     +-- 127.0.0.0/8 2 0 2
        +-- 127.0.0.0/31 1 0 0
           |-- 127.0.0.0
              /8 host LOCAL
           |-- 127.0.0.1
              /32 host LOCAL
        |-- 127.255.255.255
           /32 link BROADCAST
     +-- 192.0.2.0/24 2 0 2
        |-- 192.0.2.0
           /24 link UNICAST
        |-- 192.0.2.10
           /32 host LOCAL
Local:
  +-- 0.0.0.0/0 3 0 5
     |-- 192.0.2.10
        /32 host LOCAL
`

const ifInet6 = `00000000000000000000000000000001 01 80 10 80       lo
20010db8000000000000000000000010 02 40 00 00     eth0
`

func TestParseProcNet(t *testing.T) {
	tcp, err := ParseProcNet([]byte(procTCP), "tcp")
	if err != nil {
		t.Fatal(err)
	}
	want := []Listener{{"tcp", "0.0.0.0", 80}, {"tcp", "127.0.0.1", 8080}}
	if !slices.Equal(tcp, want) {
		t.Fatalf("tcp %v", tcp)
	}
	tcp6, err := ParseProcNet([]byte(procTCP6), "tcp")
	if err != nil || len(tcp6) != 2 || tcp6[0].Addr != "::" || tcp6[0].Port != 443 || tcp6[1].Addr != "::1" {
		t.Fatalf("tcp6 %v %v", tcp6, err)
	}
	udp, err := ParseProcNet([]byte(procUDP), "udp")
	if err != nil || len(udp) != 1 || udp[0] != (Listener{"udp", "192.0.2.50", 53}) {
		t.Fatalf("udp %v %v", udp, err)
	}
	if _, err := ParseProcNet([]byte("garbage\n"), "tcp"); err == nil {
		t.Fatal("unexpected header accepted")
	}
}

func TestParseFibTrieAndIfInet6(t *testing.T) {
	got := ParseFibTrie([]byte(fibTrie))
	if len(got) != 2 || got[0].String() != "127.0.0.1" || got[1].String() != "192.0.2.10" {
		t.Fatalf("fib %v", got)
	}
	v6 := ParseIfInet6([]byte(ifInet6))
	if len(v6) != 2 || v6[0].String() != "::1" || v6[1].String() != "2001:db8::10" {
		t.Fatalf("if_inet6 %v", v6)
	}
	c := candidateInterfaces([]Iface{{Name: "lo"}, {Name: "eth0"}, {Name: "docker0", DevType: "bridge"}, {Name: "br-1a2b"},
		{Name: "veth12"}, {Name: "eth0.50", DevType: "vlan"}, {Name: "mv0", DevType: "macvlan"}, {Name: "enp3s0"}})
	if !slices.Equal(c, []string{"enp3s0", "eth0", "eth0.50"}) {
		t.Fatalf("candidates %v", c)
	}
}

func ctr(name, status, policy string, ports map[string][][2]string) container.InspectResponse {
	c := container.InspectResponse{Name: "/" + name, State: &container.State{Status: container.ContainerState(status), Running: status == "running"},
		HostConfig: &container.HostConfig{RestartPolicy: container.RestartPolicy{Name: container.RestartPolicyMode(policy)}}}
	pm := network.PortMap{}
	for p, bs := range ports {
		port, err := network.ParsePort(p)
		if err != nil {
			panic(err)
		}
		for _, b := range bs {
			pb := network.PortBinding{HostPort: b[1]}
			if b[0] != "" {
				pb.HostIP = netip.MustParseAddr(b[0])
			}
			pm[port] = append(pm[port], pb)
		}
	}
	c.HostConfig.PortBindings = pm
	return c
}

func TestPortStates(t *testing.T) {
	view := &HostView{NetOK: true, Listeners: []Listener{{"tcp", "0.0.0.0", 80}, {"udp", "127.0.0.1", 5353}},
		Local: []string{"127.0.0.1", "192.0.2.10", "::1"}}
	cs := []container.InspectResponse{
		ctr("fw-run", "running", "no", map[string][][2]string{"8080/tcp": {{"", "8080"}}}),
		ctr("fw-always", "exited", "always", map[string][][2]string{"9000/tcp": {{"192.0.2.10", "9000-9005"}}}),
		ctr("fw-stopped", "created", "unless-stopped", map[string][][2]string{"7000/udp": {{"", "7000"}}}),
	}
	pp := func(ip string, port uint32, proto string) *agentv1.PublishedPort {
		return &agentv1.PublishedPort{HostIp: ip, HostPort: port, Protocol: proto}
	}
	ports := []*agentv1.PublishedPort{
		pp("", 80, "tcp"),             // listener on 0.0.0.0
		pp("127.0.0.1", 80, "tcp"),    // specific vs wildcard listener
		pp("", 80, "udp"),             // other protocol: free
		pp("", 8080, "tcp"),           // running container
		pp("", 9003, "tcp"),           // in a stopped always range
		pp("", 7000, "udp"),           // stopped, unless-stopped
		pp("198.51.100.7", 81, "tcp"), // not an address of this node
		pp("", 0, "tcp"),              // random: not checked
		pp("", 5353, "udp"),           // wildcard wanted vs specific listener
	}
	want := []agentv1.MigrationPortHolder{
		agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_LISTENER,
		agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_LISTENER,
		agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_NONE,
		agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_CONTAINER_RUNNING,
		agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_CONTAINER_RESTARTS,
		agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_CONTAINER_STOPPED,
		agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_ADDRESS_MISSING,
		agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_NONE,
		agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_LISTENER,
	}
	got := portStates(ports, view, cs)
	for i := range want {
		if got[i].GetHolder() != want[i] {
			t.Errorf("port %d: got %v want %v", i, got[i].GetHolder(), want[i])
		}
	}
	if got[3].GetContainer() != "fw-run" || got[4].GetContainer() != "fw-always" {
		t.Fatalf("holders %v", got)
	}
	// The host view unreadable: never free, but a container still decides.
	blind := portStates([]*agentv1.PublishedPort{pp("", 80, "tcp"), pp("", 8080, "tcp")}, &HostView{}, cs)
	if blind[0].GetHolder() != agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_NOT_AVAILABLE ||
		blind[1].GetHolder() != agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_CONTAINER_RUNNING {
		t.Fatalf("blind %v", blind)
	}
}

func netInspect(name, driver string, labels, opts map[string]string, subnet string) network.Inspect {
	n := network.Inspect{Network: network.Network{Name: name, Driver: driver, Labels: labels, Options: opts,
		IPAM: network.IPAM{Driver: "default"}}}
	if subnet != "" {
		n.IPAM.Config = []network.IPAMConfig{{Subnet: netip.MustParsePrefix(subnet)}}
	}
	return n
}

func TestNetworkState(t *testing.T) {
	lan := &agentv1.RestoreNetworkCreateParams{Name: "fw-lan", Driver: "macvlan", Options: map[string]string{"parent": "eth0.50"},
		Labels: map[string]string{"io.example.team": "ops"}, Ipam: []*agentv1.IpamPool{{Subnet: "192.0.2.0/24"}}}
	view := &HostView{SysOK: true, Interfaces: []Iface{{Name: "eth0"}, {Name: "enp3s0"}, {Name: "eth1"}}}
	chk := &agentv1.MigrationNetworkCheck{Spec: lan, FixedIpv4: []string{"192.0.2.50"}}
	st := networkState(chk, nil, view, nil)
	if st.GetStatus() != agentv1.MigrationNetworkStatus_MIGRATION_NETWORK_STATUS_ABSENT ||
		st.GetParentStatus() != agentv1.MigrationParentStatus_MIGRATION_PARENT_STATUS_VLAN_CREATED || !st.GetAddressesProbeable() {
		t.Fatalf("absent %v", st)
	}
	// The user's interface keeps the VLAN suffix.
	chk.ParentOverride = "enp3s0"
	if st := networkState(chk, nil, view, nil); st.GetParent() != "enp3s0.50" {
		t.Fatalf("override %v", st)
	}
	chk.ParentOverride = ""
	// Missing base.
	if st := networkState(chk, nil, &HostView{SysOK: true, Interfaces: []Iface{{Name: "eth1"}}}, nil); st.GetParentStatus() !=
		agentv1.MigrationParentStatus_MIGRATION_PARENT_STATUS_MISSING {
		t.Fatalf("missing %v", st)
	}
	// Overlap with another network, an ipvlan on the same parent with or without a running container.
	other := netInspect("fw-other", "bridge", nil, nil, "192.0.2.128/25")
	if st := networkState(chk, []network.Inspect{other}, view, nil); st.GetStatus() != agentv1.MigrationNetworkStatus_MIGRATION_NETWORK_STATUS_SUBNET_OVERLAP ||
		st.GetOverlapsWith() != "fw-other" {
		t.Fatalf("overlap %v", st)
	}
	ipv := netInspect("fw-ipv", "ipvlan", nil, map[string]string{"parent": "eth0.50"}, "203.0.113.0/24")
	if st := networkState(chk, []network.Inspect{ipv}, view, nil); st.GetParentStatus() != agentv1.MigrationParentStatus_MIGRATION_PARENT_STATUS_SHARED_IDLE {
		t.Fatalf("shared %v", st)
	}
	if st := networkState(chk, []network.Inspect{ipv}, view, map[string]bool{"fw-ipv": true}); st.GetParentStatus() != agentv1.MigrationParentStatus_MIGRATION_PARENT_STATUS_BUSY {
		t.Fatalf("busy %v", st)
	}
	// Same name: same settings, other labels, other settings.
	same := netInspect("fw-lan", "macvlan", map[string]string{"io.example.team": "ops"}, map[string]string{"parent": "eth0.50"}, "192.0.2.0/24")
	if st := networkState(chk, []network.Inspect{same}, view, nil); st.GetStatus() != agentv1.MigrationNetworkStatus_MIGRATION_NETWORK_STATUS_SAME {
		t.Fatalf("same %v", st)
	}
	same.Labels = nil
	if st := networkState(chk, []network.Inspect{same}, view, nil); st.GetStatus() != agentv1.MigrationNetworkStatus_MIGRATION_NETWORK_STATUS_LABELS_DIFFER {
		t.Fatalf("labels %v", st)
	}
	same.Driver = "ipvlan"
	if st := networkState(chk, []network.Inspect{same}, view, nil); st.GetStatus() != agentv1.MigrationNetworkStatus_MIGRATION_NETWORK_STATUS_CONFLICT ||
		!slices.Contains(st.GetDifferences(), "driver") {
		t.Fatalf("conflict %v", st)
	}
	// ipvlan L3 and IPv6-only fixed addresses cannot be probed; a bridge has no parent.
	l3 := &agentv1.MigrationNetworkCheck{Spec: &agentv1.RestoreNetworkCreateParams{Name: "fw-l3", Driver: "ipvlan",
		Options: map[string]string{"parent": "eth1", "ipvlan_mode": "l3"}}, FixedIpv4: []string{"198.51.100.5"}}
	if st := networkState(l3, nil, view, nil); st.GetAddressesProbeable() {
		t.Fatal("ipvlan l3 probeable")
	}
	v6 := &agentv1.MigrationNetworkCheck{Spec: lan, FixedIpv6: []string{"2001:db8::5"}}
	if st := networkState(v6, nil, view, nil); st.GetAddressesProbeable() {
		t.Fatal("IPv6 only probeable")
	}
	br := &agentv1.MigrationNetworkCheck{Spec: &agentv1.RestoreNetworkCreateParams{Name: "fw-br"}}
	if st := networkState(br, nil, view, nil); st.GetParentStatus() != agentv1.MigrationParentStatus_MIGRATION_PARENT_STATUS_NOT_APPLICABLE {
		t.Fatalf("bridge %v", st)
	}
}

// The user may pick a VLAN interface the arrival node already has: it is the parent itself. The
// VLAN number is added only to an interface that has none.
func TestParentOverrideVLAN(t *testing.T) {
	view := &HostView{SysOK: true, Interfaces: []Iface{{Name: "enp3s0"}, {Name: "enp3s0.50", DevType: "vlan"},
		{Name: "enp4s0"}, {Name: "vlan50", DevType: "vlan"}, {Name: "bond0.60"}}}
	const (
		present = agentv1.MigrationParentStatus_MIGRATION_PARENT_STATUS_PRESENT
		created = agentv1.MigrationParentStatus_MIGRATION_PARENT_STATUS_VLAN_CREATED
		missing = agentv1.MigrationParentStatus_MIGRATION_PARENT_STATUS_MISSING
	)
	for _, c := range []struct {
		parent, override, want string
		status                 agentv1.MigrationParentStatus
	}{
		{"eth0.50", "enp3s0", "enp3s0.50", present},
		{"eth0.50", "enp3s0.50", "enp3s0.50", present},
		{"eth0.50", "vlan50", "vlan50", present},
		{"eth0.50", "enp4s0", "enp4s0.50", created},
		{"eth0.50", "enp4s0.50", "enp4s0.50", created},
		{"eth0", "vlan50", "vlan50", present},
		{"eth0", "enp4s0", "enp4s0", present},
		{"vlan70", "enp4s0", "enp4s0", present},
		// The Engine refuses a parent it would have to create under a name with two dots, and
		// one whose suffix is not a VLAN number.
		{"eth0.60", "bond0.60", "bond0.60", present},
		{"enp3s0.50.60", "", "enp3s0.50.60", missing},
		{"enp3s0.lan", "", "enp3s0.lan", missing},
		{"enp3s0.4095", "", "enp3s0.4095", missing},
	} {
		st := networkState(&agentv1.MigrationNetworkCheck{ParentOverride: c.override, Spec: &agentv1.RestoreNetworkCreateParams{
			Name: "fw-lan", Driver: "macvlan", Options: map[string]string{"parent": c.parent}}}, nil, view, nil)
		if st.GetParent() != c.want || st.GetParentStatus() != c.status {
			t.Errorf("%s with %q: %s %s, want %s %s", c.parent, c.override, st.GetParent(), st.GetParentStatus(), c.want, c.status)
		}
	}
}

func TestRelayFraming(t *testing.T) {
	data := bytes.Repeat([]byte("ferryway-image-"), 200_000) // 3 MB: several frames
	var framed bytes.Buffer
	fw := newFrameWriter(&framed)
	if _, err := io.Copy(fw, bytes.NewReader(data)); err != nil {
		t.Fatal(err)
	}
	tr, err := fw.Close(true)
	if err != nil {
		t.Fatal(err)
	}
	sum := sha256.Sum256(data)
	if tr.Bytes != uint64(len(data)) || tr.SHA256 != hex.EncodeToString(sum[:]) {
		t.Fatalf("trailer %+v", tr)
	}
	var out bytes.Buffer
	if _, err := unframe(bytes.NewReader(framed.Bytes()), &out); err != nil || !bytes.Equal(out.Bytes(), data) {
		t.Fatalf("unframe: %v (%d bytes)", err, out.Len())
	}
	// A cut stream, a failed source, a trailer that does not match.
	cut := framed.Bytes()[:framed.Len()/2]
	if _, err := unframe(bytes.NewReader(cut), io.Discard); !errors.Is(err, errRelay) {
		t.Fatalf("cut: %v", err)
	}
	var bad bytes.Buffer
	fw = newFrameWriter(&bad)
	_, _ = fw.Write(data[:1000])
	_, _ = fw.Close(false)
	if _, err := unframe(bytes.NewReader(bad.Bytes()), io.Discard); !errors.Is(err, errRelay) {
		t.Fatalf("ok=false: %v", err)
	}
	forged := bytes.Replace(framed.Bytes(), []byte(tr.SHA256), []byte(strings.Repeat("0", 64)), 1)
	if _, err := unframe(bytes.NewReader(forged), io.Discard); !errors.Is(err, errRelay) {
		t.Fatalf("sha mismatch: %v", err)
	}
}

func buildTar(t *testing.T, files map[string]string) []byte {
	t.Helper()
	var b bytes.Buffer
	tw := tar.NewWriter(&b)
	names := make([]string, 0, len(files))
	for n := range files {
		names = append(names, n)
	}
	slices.Sort(names)
	for _, n := range names {
		if err := tw.WriteHeader(&tar.Header{Name: n, Mode: 0o644, Size: int64(len(files[n])), Typeflag: tar.TypeReg}); err != nil {
			t.Fatal(err)
		}
		_, _ = tw.Write([]byte(files[n]))
	}
	_ = tw.Close()
	return b.Bytes()
}

func TestScanImageTar(t *testing.T) {
	classic := buildTar(t, map[string]string{
		"manifest.json":   `[{"Config":"blobs/sha256/aa","RepoTags":["example/local-app:1"],"Layers":["blobs/sha256/bb"]}]`,
		"repositories":    `{"example/local-app":{"1":"aa"}}`,
		"blobs/sha256/bb": strings.Repeat("x", 5000),
	})
	ts, err := ScanImageTar(bytes.NewReader(classic))
	sum := sha256.Sum256(classic)
	if err != nil || !slices.Equal(ts.Names, []string{"example/local-app:1"}) || ts.Bytes != uint64(len(classic)) ||
		ts.SHA256 != hex.EncodeToString(sum[:]) {
		t.Fatalf("classic %+v %v", ts, err)
	}
	ix, _ := json.Marshal(map[string]any{"manifests": []any{map[string]any{"annotations": map[string]string{
		"io.containerd.image.name": "docker.io/example/local-app:1", "org.opencontainers.image.ref.name": "1"}}}})
	cd := buildTar(t, map[string]string{"index.json": string(ix), "oci-layout": `{"imageLayoutVersion":"1.0.0"}`,
		"manifest.json": `[{"RepoTags":["example/local-app:1"]}]`})
	if ts, err := ScanImageTar(bytes.NewReader(cd)); err != nil || !slices.Equal(ts.Names, []string{"example/local-app:1"}) {
		t.Fatalf("containerd %+v %v", ts, err)
	}
	// The image's ids: the configuration's digest (classic store) and the manifest's (containerd
	// store); a tar with two images names none.
	cfg, man := strings.Repeat("a", 64), "sha256:"+strings.Repeat("b", 64)
	two := `{"digest":"` + man + `","annotations":{"io.containerd.image.name":"docker.io/example/local-app:1"}}`
	both := buildTar(t, map[string]string{"manifest.json": `[{"Config":"blobs/sha256/` + cfg + `","RepoTags":["example/local-app:1"]}]`,
		"index.json": `{"manifests":[` + two + `,` + two + `]}`})
	if ts, err := ScanImageTar(bytes.NewReader(both)); err != nil || !slices.Equal(ts.ImageIDs, []string{"sha256:" + cfg, man}) {
		t.Fatalf("ids %+v %v", ts, err)
	}
	multi := buildTar(t, map[string]string{"manifest.json": `[{"Config":"` + cfg + `.json","RepoTags":["example/a:1"]},{"Config":"` + cfg + `.json","RepoTags":["example/b:1"]}]`})
	if ts, err := ScanImageTar(bytes.NewReader(multi)); err != nil || len(ts.ImageIDs) != 0 {
		t.Fatalf("two images %+v %v", ts, err)
	}
	// A tar that would retag something else is reported with that name.
	evil := buildTar(t, map[string]string{"manifest.json": `[{"RepoTags":["example/local-app:1","ferryway/agent:latest"]}]`})
	if ts, _ := ScanImageTar(bytes.NewReader(evil)); !slices.Equal(ts.Names, []string{"example/local-app:1", "ferryway/agent:latest"}) {
		t.Fatalf("evil %+v", ts)
	}
	if _, err := ScanImageTar(strings.NewReader("not a tar at all, but long enough to be read as a header block....")); err == nil {
		t.Fatal("garbage accepted")
	}
	if normalizeRef("nginx") != "nginx:latest" || normalizeRef("docker.io/library/nginx:1.27") != "nginx:1.27" {
		t.Fatal("normalize")
	}
}

// The Engine cleans the entry names and follows links when it reads a tar (28.0.4 and 29.10.0
// apply the names of "././manifest.json"): a metadata file pass 1 would not read as the Engine
// does makes the tar unreadable.
func TestScanImageTarHiddenNames(t *testing.T) {
	const tag = `[{"RepoTags":["ferryway/agent:latest"]}]`
	type entry struct {
		name, body, link string
		typ              byte
	}
	file := func(name, body string) entry { return entry{name: name, body: body, typ: tar.TypeReg} }
	good := file("manifest.json", `[{"RepoTags":["example/local-app:1"]}]`)
	scan := func(es ...entry) (TarScan, error) {
		var b bytes.Buffer
		tw := tar.NewWriter(&b)
		for _, e := range es {
			if err := tw.WriteHeader(&tar.Header{Name: e.name, Linkname: e.link, Mode: 0o644, Size: int64(len(e.body)), Typeflag: e.typ}); err != nil {
				t.Fatal(err)
			}
			_, _ = tw.Write([]byte(e.body))
		}
		_ = tw.Close()
		return ScanImageTar(&b)
	}
	for name, es := range map[string][]entry{
		"dots":              {file("././manifest.json", tag)},
		"dots index":        {good, file("././index.json", `{"manifests":[]}`)},
		"double slash":      {file(".//manifest.json", tag)},
		"parent":            {file("a/../manifest.json", tag)},
		"above the root":    {file("../manifest.json", tag)},
		"absolute":          {file("/manifest.json", tag)},
		"repositories":      {good, file("/repositories", `{"ferryway/agent":{"latest":"aa"}}`)},
		"through a link":    {good, {name: "x", link: ".", typ: tar.TypeSymlink}, file("x/manifest.json", tag)},
		"symlink":           {file("blob", tag), {name: "manifest.json", link: "blob", typ: tar.TypeSymlink}},
		"symlink besides":   {good, {name: "index.json", link: "blob", typ: tar.TypeSymlink}},
		"hardlink":          {file("blob", tag), {name: "manifest.json", link: "blob", typ: tar.TypeLink}},
		"directory":         {good, {name: "index.json/", typ: tar.TypeDir}},
		"twice":             {good, file("manifest.json", tag)},
		"twice, dotted":     {good, file("./manifest.json", tag)},
		"no metadata":       {file("blob", "x")},
		"only repositories": {file("repositories", `{"example/local-app":{"1":"aa"}}`)},
	} {
		if ts, err := scan(es...); err == nil {
			t.Errorf("%s: accepted, names %v", name, ts.Names)
		}
	}
	for name, es := range map[string][]entry{
		"plain":  {{name: "blobs/", typ: tar.TypeDir}, file("blobs/sha256/aa", "x"), good},
		"dotted": {{name: "./", typ: tar.TypeDir}, file("./manifest.json", good.body)},
		"layer link of an older archive": {good, file("aa/layer.tar", "x"),
			{name: "bb/layer.tar", link: "../aa/layer.tar", typ: tar.TypeSymlink}},
	} {
		if ts, err := scan(es...); err != nil || !slices.Equal(ts.Names, []string{"example/local-app:1"}) {
			t.Errorf("%s: %v %v", name, ts.Names, err)
		}
	}
}

func TestLoadStreamError(t *testing.T) {
	if err := loadStreamError(strings.NewReader(`{"stream":"Loaded image: example/local-app:1\n"}` + "\n")); err != nil {
		t.Fatal(err)
	}
	bad := `{"errorDetail":{"message":"short read: unexpected EOF"},"error":"short read"}` + "\n"
	var fe *failErr
	if err := loadStreamError(strings.NewReader(bad)); !errors.As(err, &fe) || fe.code != agentv1.MigrationFailure_MIGRATION_FAILURE_LOAD ||
		strings.Contains(fe.detail, "short read") {
		t.Fatalf("got %v", err)
	}
}

func TestFilesystems(t *testing.T) {
	items := []*agentv1.MigrationSpaceItem{{Kind: "volume", Name: "fw-db", Bytes: 100}, {Kind: "bind", Name: "/srv/fw/conf", Bytes: 10},
		{Kind: "image", Name: "example/local-app:1", Bytes: 1000}, {Kind: "bind", Name: "/mnt/x", Bytes: 5}}
	fs := map[string]FSInfo{
		"/var/lib/docker":     {Dev: 1, Free: 5000, OK: true},
		"/var/lib/containerd": {Dev: 2, Free: 3000, OK: true},
		"/srv/fw/conf":        {Dev: 1, Free: 5000, OK: true},
	}
	got := filesystems(items, fs, "/var/lib/docker", true, nil)
	if len(got) != 3 {
		t.Fatalf("groups %v", got)
	}
	if !slices.Equal(got[0].GetItems(), []string{"volume:fw-db", "bind:/srv/fw/conf"}) || got[0].GetNeedBytes() != 110 || got[0].GetFreeBytes() != 5000 {
		t.Fatalf("docker root %v", got[0])
	}
	if !slices.Equal(got[1].GetItems(), []string{"image:example/local-app:1"}) || got[1].GetFreeBytes() != 3000 {
		t.Fatalf("containerd %v", got[1])
	}
	if got[2].GetMeasured() || !slices.Equal(got[2].GetItems(), []string{"bind:/mnt/x"}) {
		t.Fatalf("unknown %v", got[2])
	}
	// Without a system containerd, images count on DockerRootDir.
	if got := filesystems(items[2:3], fs, "/var/lib/docker", false, nil); got[0].GetFreeBytes() != 5000 {
		t.Fatalf("no containerd %v", got)
	}
}

func TestPlatform(t *testing.T) {
	if p, err := parsePlatform("linux/arm/v7"); err != nil || p.Variant != "v7" || p.Architecture != "arm" {
		t.Fatalf("%v %v", p, err)
	}
	for _, bad := range []string{"", "linux", "linux/amd64/v1/x", "linux/am d64"} {
		if _, err := parsePlatform(bad); err == nil {
			t.Errorf("%q accepted", bad)
		}
	}
	if !apiAtLeast("1.48", "1.47") || apiAtLeast("1.46", "1.47") || !apiAtLeast("2.0", "1.47") {
		t.Fatal("api compare")
	}
}
