package restore

import (
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"github.com/moby/moby/api/types/container"

	"ferryway/agent/internal/dockerfake"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

func volumeOp(id, name string, opts, labels map[string]string) *agentv1.Operation {
	return &agentv1.Operation{OperationId: id, Type: TypeVolumeCreate,
		TypedParams: &agentv1.Operation_RestoreVolumeCreate{RestoreVolumeCreate: &agentv1.RestoreVolumeCreateParams{
			Name: name, DriverOpts: opts, Labels: labels}}}
}

func TestVolumeCreate(t *testing.T) {
	h := newHarness(t)
	labels := map[string]string{"com.docker.compose.project": "wa10-app", "com.docker.compose.volume": "db"}
	res, _ := h.do(volumeOp("v1", "wa10-app_db", nil, labels))
	if !res.GetRestoreVolumeCreate().GetCreated() || res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
		t.Fatalf("got %v", res)
	}
	if len(h.f.volumes) != 1 || h.f.volumes[0].Labels["com.docker.compose.volume"] != "db" {
		t.Fatalf("create call: %+v", h.f.volumes)
	}
	// Same settings again: existed, nothing created.
	res, _ = h.do(volumeOp("v2", "wa10-app_db", nil, labels))
	if !res.GetRestoreVolumeCreate().GetExisted() || res.GetRestoreVolumeCreate().GetLabelsDiffer() || len(h.f.volumes) != 1 {
		t.Fatalf("got %v", res)
	}
	// Other labels: existed, reported.
	res, _ = h.do(volumeOp("v3", "wa10-app_db", nil, nil))
	if !res.GetRestoreVolumeCreate().GetExisted() || !res.GetRestoreVolumeCreate().GetLabelsDiffer() {
		t.Fatalf("got %v", res)
	}
	// Other options: conflict; the option values never reach the detail.
	res, _ = h.do(volumeOp("v4", "wa10-app_db", map[string]string{"type": "cifs", "o": "username=u,password=test-only-secret", "device": "//192.0.2.5/s"}, labels))
	if res.GetRestoreVolumeCreate().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_CONFLICT || strings.Contains(res.String(), "test-only-secret") {
		t.Fatalf("got %v", res)
	}
}

func TestVolumeValidation(t *testing.T) {
	bad := []*agentv1.Operation{
		volumeOp("a", "", nil, nil),
		volumeOp("b", strings.Repeat("ab", 32), nil, nil), // anonymous
		volumeOp("c", "wa10-x", map[string]string{"type": "ext4", "device": "/dev/sdb1"}, nil),
		volumeOp("d", "wa10-x", map[string]string{"type": "none", "o": "bind", "device": "/etc"}, nil),
		volumeOp("e", "wa10-x", map[string]string{"type": "none", "o": "ro", "device": "/srv/x"}, nil),
		volumeOp("f", "wa10-x", map[string]string{"size": "10G"}, nil),
		volumeOp("g", "wa10-x", map[string]string{"type": "none", "o": "bind", "device": "srv/x"}, nil),
		volumeOp("h", "wa10/x", nil, nil),
	}
	for _, op := range bad {
		if validateVolumeCreate(op) == nil {
			t.Errorf("%s accepted", op.GetOperationId())
		}
	}
	good := []*agentv1.Operation{
		volumeOp("i", "wa10-x", map[string]string{"type": "none", "o": "bind", "device": "/srv/wa10/x"}, nil),
		volumeOp("j", "wa10-x", map[string]string{"type": "nfs", "o": "addr=192.0.2.5,rw", "device": ":/export"}, nil),
		volumeOp("k", "wa10-x", nil, map[string]string{"com.docker.compose.project": "wa10"}),
	}
	for _, op := range good {
		if err := validateVolumeCreate(op); err != nil {
			t.Errorf("%s refused: %v", op.GetOperationId(), err)
		}
	}
}

func networkOp(id string, p *agentv1.RestoreNetworkCreateParams) *agentv1.Operation {
	return &agentv1.Operation{OperationId: id, Type: TypeNetworkCreate,
		TypedParams: &agentv1.Operation_RestoreNetworkCreate{RestoreNetworkCreate: p}}
}

func TestNetworkCreate(t *testing.T) {
	h := newHarness(t)
	p := &agentv1.RestoreNetworkCreateParams{Name: "wa10-front", Driver: "bridge",
		Labels: map[string]string{"com.docker.compose.project": "wa10-app", "com.docker.compose.network": "front"},
		Ipam:   []*agentv1.IpamPool{{Subnet: "198.51.100.0/24"}}}
	res, _ := h.do(networkOp("n1", p))
	if !res.GetRestoreNetworkCreate().GetCreated() {
		t.Fatalf("got %v", res)
	}
	got := h.f.networks["wa10-front"]
	if got.IPAM == nil || len(got.IPAM.Config) != 1 || got.IPAM.Config[0].Gateway.IsValid() || got.IPAM.Config[0].Subnet.String() != "198.51.100.0/24" {
		t.Fatalf("ipam: %+v (no gateway may be invented)", got.IPAM)
	}
	res, _ = h.do(networkOp("n2", p))
	if !res.GetRestoreNetworkCreate().GetExisted() || res.GetRestoreNetworkCreate().GetLabelsDiffer() {
		t.Fatalf("got %v", res)
	}
	// Same settings, made by hand without Compose's labels: existed, labels reported.
	h.f.AddNetwork(dockerfake.Network("net-plain", "wa10-plain", "bridge", nil, nil, []map[string]string{{"Subnet": "198.51.100.0/24"}}))
	plain := &agentv1.RestoreNetworkCreateParams{Name: "wa10-plain", Labels: p.GetLabels(), Ipam: p.GetIpam()}
	res, _ = h.do(networkOp("n2b", plain))
	if !res.GetRestoreNetworkCreate().GetExisted() || !res.GetRestoreNetworkCreate().GetLabelsDiffer() {
		t.Fatalf("got %v", res)
	}
	// Attachable and the IPAM driver are settings: a difference is a conflict.
	plain.Attachable, plain.IpamDriver = true, "wa10-ipam"
	res, _ = h.do(networkOp("n2c", plain))
	if d := res.GetRestoreNetworkCreate(); d.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_CONFLICT ||
		!slices.Equal(d.GetDifferences(), []string{"attachable", "ipam_driver"}) {
		t.Fatalf("got %v", res)
	}
	// Same name, other subnet and driver: conflict with the setting names.
	h.f.AddNetwork(dockerfake.Network("net-x", "wa10-mac", "macvlan", nil, map[string]string{"parent": "eth1"},
		[]map[string]string{{"Subnet": "192.0.2.0/24", "Gateway": "192.0.2.1"}}))
	res, _ = h.do(networkOp("n3", &agentv1.RestoreNetworkCreateParams{Name: "wa10-mac", Driver: "macvlan",
		Options: map[string]string{"parent": "eth0"}, Ipam: []*agentv1.IpamPool{{Subnet: "192.0.2.0/24"}}}))
	d := res.GetRestoreNetworkCreate()
	if d.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_CONFLICT || !slices.Equal(d.GetDifferences(), []string{"options"}) {
		t.Fatalf("got %v", res)
	}
	// Gateway chosen by the engine is not a difference when none is given (K8).
	res, _ = h.do(networkOp("n4", &agentv1.RestoreNetworkCreateParams{Name: "wa10-mac", Driver: "macvlan",
		Options: map[string]string{"parent": "eth1"}, Ipam: []*agentv1.IpamPool{{Subnet: "192.0.2.0/24"}}}))
	if !res.GetRestoreNetworkCreate().GetExisted() {
		t.Fatalf("got %v", res)
	}
}

// Phase 2 (P25): auxiliary addresses and the IPv4 flag are created and compared.
func TestNetworkCreateAuxAndIPv4(t *testing.T) {
	h := newHarness(t)
	v4 := false
	p := &agentv1.RestoreNetworkCreateParams{Name: "wa10-lan", Driver: "macvlan", EnableIpv4: &v4,
		Options: map[string]string{"parent": "eth0"},
		Ipam:    []*agentv1.IpamPool{{Subnet: "192.0.2.0/24", AuxAddresses: map[string]string{"router": "192.0.2.2"}}}}
	if res, _ := h.do(networkOp("a1", p)); !res.GetRestoreNetworkCreate().GetCreated() {
		t.Fatalf("got %v", res)
	}
	o := h.f.networks["wa10-lan"]
	if o.EnableIPv4 == nil || *o.EnableIPv4 || o.IPAM.Config[0].AuxAddress["router"].String() != "192.0.2.2" {
		t.Fatalf("create options: %+v %+v", o.EnableIPv4, o.IPAM.Config)
	}
	// An existing network without them differs in both (the fake keeps neither).
	h.f.AddNetwork(dockerfake.Network("net-y", "wa10-lan2", "macvlan", nil, map[string]string{"parent": "eth0"},
		[]map[string]string{{"Subnet": "192.0.2.0/24"}}))
	v4 = true
	p2 := &agentv1.RestoreNetworkCreateParams{Name: "wa10-lan2", Driver: "macvlan", EnableIpv4: &v4,
		Options: map[string]string{"parent": "eth0"},
		Ipam:    []*agentv1.IpamPool{{Subnet: "192.0.2.0/24", AuxAddresses: map[string]string{"router": "192.0.2.2"}}}}
	res, _ := h.do(networkOp("a2", p2))
	if d := res.GetRestoreNetworkCreate().GetDifferences(); !slices.Equal(d, []string{"enable_ipv4", "ipam"}) {
		t.Fatalf("got %v", res)
	}
	// Not given (an older central): not compared.
	p2.EnableIpv4, p2.Ipam[0].AuxAddresses = nil, nil
	if res, _ := h.do(networkOp("a3", p2)); !res.GetRestoreNetworkCreate().GetExisted() {
		t.Fatalf("got %v", res)
	}
	if validateNetworkCreate(networkOp("a4", &agentv1.RestoreNetworkCreateParams{Name: "wa10-x",
		Ipam: []*agentv1.IpamPool{{Subnet: "192.0.2.0/24", AuxAddresses: map[string]string{"r": "198.51.100.2"}}}})) == nil {
		t.Fatal("auxiliary address outside the subnet accepted")
	}
}

func TestNetworkValidation(t *testing.T) {
	bad := []*agentv1.RestoreNetworkCreateParams{
		{Name: "bridge"},
		{Name: "wa10-x", Driver: "overlay"},
		{Name: "wa10-x", Ipam: []*agentv1.IpamPool{{Subnet: "not-a-subnet"}}},
		{Name: "wa10-x", Ipam: []*agentv1.IpamPool{{Subnet: "192.0.2.0/24", Gateway: "198.51.100.1"}}},
		{Name: "wa10-x", Ipam: []*agentv1.IpamPool{{Subnet: "192.0.2.0/24", IpRange: "192.0.2.0/16"}}},
		{Name: "wa10-x", Driver: "macvlan", Options: map[string]string{"parent": "eth0; rm"}},
	}
	for i, p := range bad {
		if validateNetworkCreate(networkOp("x", p)) == nil {
			t.Errorf("case %d accepted", i)
		}
	}
}

func TestRestartPolicy(t *testing.T) {
	h := newHarness(t)
	web := composeContainer("wa10-app", "web", "running")
	db := composeContainer("wa10-app", "db", "exited")
	db.Restart, db.MaxRetry = "on-failure", 3
	h.f.AddContainer(web.JSON())
	h.f.AddContainer(db.JSON())
	res, _ := h.do(policyOp("p1"))
	r := res.GetRestoreRestartPolicy()
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || len(r.GetPrevious()) != 2 {
		t.Fatalf("got %v", res)
	}
	prev := map[string]*agentv1.RestoreContainerPolicy{}
	for _, p := range r.GetPrevious() {
		prev[p.GetContainer()] = p
	}
	if prev["wa10-app-web-1"].GetName() != "unless-stopped" || prev["wa10-app-db-1"].GetName() != "on-failure" || prev["wa10-app-db-1"].GetMaxRetries() != 3 {
		t.Fatalf("previous: %v", r.GetPrevious())
	}
	for _, p := range h.f.updates {
		if p.Name != container.RestartPolicyDisabled {
			t.Fatalf("update: %+v", p)
		}
	}
	if !slices.Equal(r.GetRunning(), []string{"wa10-app-web-1"}) {
		t.Fatalf("running: %v", r.GetRunning())
	}
	// Put back, one container gone (tolerated, listed).
	op := &agentv1.Operation{OperationId: "p2", Type: TypeRestartPolicy, TypedParams: &agentv1.Operation_RestoreRestartPolicy{
		RestoreRestartPolicy: &agentv1.RestoreRestartPolicyParams{StackKey: "compose:wa10-app",
			Action: agentv1.RestorePolicyAction_RESTORE_POLICY_ACTION_RESTORE, Policies: append(r.GetPrevious(),
				&agentv1.RestoreContainerPolicy{Container: "wa10-app-gone-1", Name: "always"})}}}
	res, _ = h.do(op)
	r2 := res.GetRestoreRestartPolicy()
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || !slices.Equal(r2.GetMissing(), []string{"wa10-app-gone-1"}) {
		t.Fatalf("got %v", res)
	}
	if p := h.f.updates[dockerfake.ID("wa10-app-db-1")]; p.Name != "on-failure" || p.MaximumRetryCount != 3 {
		t.Fatalf("db policy: %+v", p)
	}
	// A stack whose containers are gone (Portainer's stop removes them): not an error.
	res, _ = h.do(&agentv1.Operation{OperationId: "p3", Type: TypeRestartPolicy, TypedParams: &agentv1.Operation_RestoreRestartPolicy{
		RestoreRestartPolicy: &agentv1.RestoreRestartPolicyParams{StackKey: "compose:wa10-gone",
			Action: agentv1.RestorePolicyAction_RESTORE_POLICY_ACTION_SET_NO}}})
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || len(res.GetRestoreRestartPolicy().GetPrevious()) != 0 {
		t.Fatalf("got %v", res)
	}
}

func TestRestartPolicyValidation(t *testing.T) {
	mk := func(a agentv1.RestorePolicyAction, ps ...*agentv1.RestoreContainerPolicy) *agentv1.Operation {
		return &agentv1.Operation{Type: TypeRestartPolicy, TypedParams: &agentv1.Operation_RestoreRestartPolicy{
			RestoreRestartPolicy: &agentv1.RestoreRestartPolicyParams{StackKey: "compose:wa10-app", Action: a, Policies: ps}}}
	}
	bad := []*agentv1.Operation{
		mk(agentv1.RestorePolicyAction_RESTORE_POLICY_ACTION_UNSPECIFIED),
		mk(agentv1.RestorePolicyAction_RESTORE_POLICY_ACTION_RESTORE),
		mk(agentv1.RestorePolicyAction_RESTORE_POLICY_ACTION_RESTORE, &agentv1.RestoreContainerPolicy{Container: "a", Name: "sometimes"}),
		mk(agentv1.RestorePolicyAction_RESTORE_POLICY_ACTION_RESTORE, &agentv1.RestoreContainerPolicy{Container: "a", Name: "always", MaxRetries: 2}),
		mk(agentv1.RestorePolicyAction_RESTORE_POLICY_ACTION_SET_NO, &agentv1.RestoreContainerPolicy{Container: "a", Name: "no"}),
	}
	for i, op := range bad {
		if validateRestartPolicy(op) == nil {
			t.Errorf("case %d accepted", i)
		}
	}
}

func TestProtectedPath(t *testing.T) {
	for p, want := range map[string]bool{
		"/": true, "/var": true, "/var/lib": true, "/var/lib/docker/volumes/x": true, "/etc": true, "/home": true,
		// containerd's data may be backed up (owner decision of 11 Dec); a restore never writes
		// there: its content and snapshots serve every container of the node.
		"/proc/1": true, "/run/x": true, "/var/lib/containerd": true, "/var/lib/containerd/x": true,
		"/var/lib/containerd/io.containerd.snapshotter.v1.overlayfs/snapshots/1/fs": true,
		"/var/lib/containerd-example": false, "/srv": true,
		"/srv/wa10-app": false, "/etc/wa10-app": false, "/home/wa10/data": false, "/data": false, "/var/lib/wa10": false,
		"/usr/local/wa10": true, "/boot/x": true, "/lib64/x": true, "/bin/x": true, "/sbin/x": true, "/var/lib/dpkg/x": true,
		"/etc/ssl/private": true, "/etc/cron.d": true, "/etc/systemd/system": true, "/home/wa10": true, "/home/wa10/.ssh": true,
		"/home/wa10/bin": true, "/root": true, "/root/.config/x": true, "/root/wa10": false, "/var/log/wa10": true,
		"/var/www/wa10": false, "/var/opt/wa10": false, "/var/run/x": true, "/opt/wa10": false, "/mnt/disk1/wa10": false,
		"/media/usb/wa10": false, "/tmp/wa10": false, "/snap/x": true,
	} {
		if got := protectedPath(p, "/var/lib/docker"); got != want {
			t.Errorf("%s: %v", p, got)
		}
	}
	if !protectedPath("/data", "/data/docker") || !protectedPath("/data/docker/x", "/data/docker") {
		t.Error("a custom Docker root and its parents are protected")
	}
}

// SET_NO journals the previous policies before changing them: a repeated SET_NO, also
// from a restarted agent (a new executor on the same state directory), returns them
// again instead of "no"; a RESTORE drops the record.
func TestRestartPolicyJournal(t *testing.T) {
	h := newHarness(t)
	dir := t.TempDir()
	h.e.StateDir = dir
	web := composeContainer("wa10-app", "web", "running") // unless-stopped
	h.f.AddContainer(web.JSON())
	prevOf := func(res *agentv1.OperationResult) string {
		t.Helper()
		ps := res.GetRestoreRestartPolicy().GetPrevious()
		if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || len(ps) != 1 {
			t.Fatalf("got %v", res)
		}
		return ps[0].GetName()
	}
	res, _ := h.do(policyOp("j1"))
	if got := prevOf(res); got != "unless-stopped" {
		t.Fatalf("previous %s", got)
	}
	files, _ := filepath.Glob(filepath.Join(dir, policyDir, "*.json"))
	if len(files) != 1 {
		t.Fatalf("journal files %v", files)
	}
	if fi, err := os.Stat(files[0]); err != nil || fi.Mode().Perm() != 0o600 {
		t.Fatalf("journal file mode: %v %v", fi, err)
	}
	// The agent restarts: a new executor, same state directory, the result was lost.
	h.e = &Executor{API: h.f, Scanner: h.e.Scanner, Identity: h.e.Identity, StateDir: dir, helper: h.e.helper}
	res, _ = h.do(policyOp("j2"))
	if got := prevOf(res); got != "unless-stopped" {
		t.Fatalf("retry after restart: previous %s, want the journaled one", got)
	}
	res, _ = h.do(&agentv1.Operation{OperationId: "j3", Type: TypeRestartPolicy, TypedParams: &agentv1.Operation_RestoreRestartPolicy{
		RestoreRestartPolicy: &agentv1.RestoreRestartPolicyParams{StackKey: "compose:wa10-app",
			Action: agentv1.RestorePolicyAction_RESTORE_POLICY_ACTION_RESTORE, Policies: res.GetRestoreRestartPolicy().GetPrevious()}}})
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
		t.Fatalf("got %v", res)
	}
	if files, _ := filepath.Glob(filepath.Join(dir, policyDir, "*.json")); len(files) != 0 {
		t.Fatalf("record kept after RESTORE: %v", files)
	}
	// Set to "no" by hand afterwards: a new SET_NO reports "no".
	h.f.updates[web.ID] = container.RestartPolicy{Name: container.RestartPolicyDisabled}
	res, _ = h.do(policyOp("j4"))
	if got := prevOf(res); got != "no" {
		t.Fatalf("previous %s", got)
	}
}
