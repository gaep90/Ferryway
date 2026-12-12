//go:build integration

// Integration test of the restore operations against a real Docker Engine (light: a few
// containers from pinned images, no image built). Run by "./dev go-it-restore": the
// compiled test binary runs in a container labelled as the agent, with the Docker socket,
// on a private network, with its own directory and a work directory mounted at their host
// paths; FW_IT_BINDS is a host directory not mounted into it (bind folder fixtures). The same binary is the helper of the service containers: they run
// restic/restic:0.20.0 with the binary mounted read-only ("restore-helper" subcommand,
// handled in TestMain). The repository is served by rclone serve restic over TLS with
// client certificates (stand-in for the central's proxy). Every Docker object is named
// $FW_IT_PREFIX-* and removed at the end. All values are invented.
package restore

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/rand"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"log/slog"
	"net/netip"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
	"time"

	"github.com/moby/moby/api/pkg/stdcopy"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/api/types/network"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/definition"
	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/state"
	"ferryway/agent/internal/testpki"
)

const (
	itRestic = "restic/restic:0.20.0"
	itRclone = "rclone/rclone:1.76.1"
	itAlpine = "alpine:3.22"
	itBusy   = "busybox:1.37"
	itPW     = "test-only-it-password"
)

func TestMain(m *testing.M) {
	if len(os.Args) > 1 && os.Args[1] == HelperCommand {
		os.Exit(HelperMain(os.Args[2:], os.Stdin, os.Stdout))
	}
	os.Exit(m.Run())
}

type itEnv struct {
	t      *testing.T
	ctx    context.Context
	dc     *client.Client
	prefix string
	net    string
	work   string
	pki    string
	url    string
	e      *Executor
	h      *harness
}

func (env *itEnv) name(s string) string { return env.prefix + "-" + s }

// run runs a container to completion and returns its stdout; it fails the test on a
// non-zero exit unless allowFail.
func (env *itEnv) run(image string, entry, cmd []string, hc *container.HostConfig, allowFail bool) (string, int64) {
	env.t.Helper()
	if hc == nil {
		hc = &container.HostConfig{}
	}
	if hc.NetworkMode == "" {
		hc.NetworkMode = container.NetworkMode(env.net)
	}
	c, err := env.dc.ContainerCreate(env.ctx, client.ContainerCreateOptions{
		Name: env.name("run-" + randHex()), Config: &container.Config{Image: image, Entrypoint: entry, Cmd: cmd,
			Env: []string{"RESTIC_PASSWORD=" + itPW}}, HostConfig: hc})
	if err != nil {
		env.t.Fatalf("create %s: %v", image, err)
	}
	defer env.dc.ContainerRemove(context.Background(), c.ID, client.ContainerRemoveOptions{Force: true, RemoveVolumes: true})
	wait := env.dc.ContainerWait(env.ctx, c.ID, client.ContainerWaitOptions{Condition: container.WaitConditionNextExit})
	if _, err := env.dc.ContainerStart(env.ctx, c.ID, client.ContainerStartOptions{}); err != nil {
		env.t.Fatalf("start %s: %v", image, err)
	}
	var code int64
	select {
	case r := <-wait.Result:
		code = r.StatusCode
	case err := <-wait.Error:
		env.t.Fatalf("wait: %v", err)
	}
	logs, err := env.dc.ContainerLogs(env.ctx, c.ID, client.ContainerLogsOptions{ShowStdout: true, ShowStderr: true})
	if err != nil {
		env.t.Fatal(err)
	}
	var out, errOut bytes.Buffer
	_, _ = stdcopy.StdCopy(&out, &errOut, logs)
	logs.Close()
	if code != 0 && !allowFail {
		env.t.Fatalf("%s %v exited %d: %s", image, cmd, code, errOut.String())
	}
	return out.String(), code
}

func randHex() string {
	var b [4]byte
	_, _ = rand.Read(b[:])
	return hex.EncodeToString(b[:])
}

// restic runs restic with full access (test setup) and the node's client certificate.
func (env *itEnv) restic(binds []string, args ...string) string {
	env.t.Helper()
	full := append([]string{"-r", env.url, "--cacert", "/pki/ca.pem", "--tls-client-cert", "/pki/client.pem", "--no-cache"}, args...)
	out, _ := env.run(itRestic, nil, full, &container.HostConfig{Binds: append([]string{env.pki + ":/pki:ro"}, binds...)}, false)
	return out
}

// manifest lists type, mode, owner, size, mtime, link target and sha256 of every entry
// of a volume or host directory (root included).
func (env *itEnv) manifest(source string) string {
	env.t.Helper()
	out, _ := env.run(itAlpine, nil, []string{"sh", "-c", `cd /v && find . | sort | while read -r f; do
s=$(stat -c "%F %a %u:%g %s %Y" "$f"); t=""; [ -L "$f" ] && t=$(readlink "$f")
h=""; [ -f "$f" ] && [ ! -L "$f" ] && h=$(sha256sum "$f" | cut -c1-16); echo "$f|$s|$t|$h"; done`},
		&container.HostConfig{Binds: []string{source + ":/v:ro"}, NetworkMode: "none"}, false)
	return out
}

func writePEM(t *testing.T, path string, blocks ...[]byte) {
	t.Helper()
	if err := os.WriteFile(path, bytes.Join(blocks, nil), 0o644); err != nil {
		t.Fatal(err)
	}
}

func setupIT(t *testing.T) *itEnv {
	work := os.Getenv("FW_IT_WORK")
	if work == "" {
		t.Skip("FW_IT_WORK not set (run ./dev go-it-restore)")
	}
	prefix := os.Getenv("FW_IT_PREFIX")
	if prefix == "" || !regexp.MustCompile(`^[a-z0-9][a-z0-9-]{2,30}$`).MatchString(prefix) {
		t.Fatal("FW_IT_PREFIX must name every test object")
	}
	dc, err := client.New(client.FromEnv)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 12*time.Minute)
	t.Cleanup(cancel)
	env := &itEnv{t: t, ctx: ctx, dc: dc, prefix: prefix, net: prefix + "-net", work: work, pki: filepath.Join(work, "pki")}
	t.Cleanup(env.cleanup)

	// PKI: the central CA, the rclone server certificate, the node's client certificate.
	if err := os.MkdirAll(env.pki, 0o755); err != nil {
		t.Fatal(err)
	}
	ca := testpki.NewCA(t)
	server := ca.ServerCert(t, env.name("rclone"))
	serverKey, err := state.EncodeKey(server.PrivateKey.(*ecdsa.PrivateKey))
	if err != nil {
		t.Fatal(err)
	}
	nodeKey := testpki.NewKey(t)
	nodeCert := ca.ClientCert(t, &nodeKey.PublicKey, "node-example", time.Now().Add(-time.Hour), time.Now().Add(time.Hour))
	nodeKeyPEM, _ := state.EncodeKey(nodeKey)
	writePEM(t, filepath.Join(env.pki, "ca.pem"), ca.PEM())
	writePEM(t, filepath.Join(env.pki, "server.pem"), pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate[0]}))
	writePEM(t, filepath.Join(env.pki, "server.key"), serverKey)
	writePEM(t, filepath.Join(env.pki, "client.pem"), testpki.CertPEM(nodeCert), nodeKeyPEM)

	// rclone serve restic over TLS with client certificates.
	repoVol := env.name("repo")
	if _, err := dc.VolumeCreate(ctx, client.VolumeCreateOptions{Name: repoVol}); err != nil {
		t.Fatal(err)
	}
	rc, err := dc.ContainerCreate(ctx, client.ContainerCreateOptions{Name: env.name("rclone"),
		Config: &container.Config{Image: itRclone, Cmd: []string{"serve", "restic", "--addr", ":8443", "--cert", "/pki/server.pem",
			"--key", "/pki/server.key", "--client-ca", "/pki/ca.pem", "/data"}},
		HostConfig: &container.HostConfig{NetworkMode: container.NetworkMode(env.net),
			Binds: []string{env.pki + ":/pki:ro", repoVol + ":/data"}}})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := dc.ContainerStart(ctx, rc.ID, client.ContainerStartOptions{}); err != nil {
		t.Fatal(err)
	}
	env.url = "rest:https://" + env.name("rclone") + ":8443/repo/0193b8a0-0000-7000-8000-00000000000a/0193b8a0-0000-7000-8000-00000000000b/"
	for i := 0; ; i++ {
		_, code := env.run(itRestic, nil, []string{"-r", env.url, "--cacert", "/pki/ca.pem", "--tls-client-cert", "/pki/client.pem",
			"--no-cache", "init"}, &container.HostConfig{Binds: []string{env.pki + ":/pki:ro"}}, true)
		if code == 0 {
			break
		}
		if i == 20 {
			t.Fatal("restic init through rclone failed")
		}
		time.Sleep(500 * time.Millisecond)
	}

	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	h := newHarness(t) // only for its frame recorder
	env.h = h
	env.e = &Executor{
		API:     dc,
		Scanner: &inventory.Scanner{API: dc, Hostname: os.Hostname},
		Identity: func() (*state.Identity, error) {
			return &state.Identity{NodeID: "node-example", Key: nodeKey, Cert: nodeCert, CertPEM: testpki.CertPEM(nodeCert), CA: ca.Cert}, nil
		},
		Log:          slog.New(slog.NewTextHandler(os.Stderr, nil)),
		HelperImage:  itRestic,
		HelperCmd:    []string{exe, HelperCommand, "-restic", "/usr/bin/restic", "-compose", "/it-compose"},
		HelperMounts: []mount.Mount{{Type: mount.TypeBind, Source: filepath.Dir(exe), Target: filepath.Dir(exe), ReadOnly: true}},
		NamePrefix:   env.name("svc-"),
	}
	if c := os.Getenv("FW_IT_COMPOSE"); c != "" {
		env.e.HelperMounts = append(env.e.HelperMounts, mount.Mount{Type: mount.TypeBind, Source: c, Target: "/it-compose", ReadOnly: true})
	}
	h.e = env.e
	return env
}

func (env *itEnv) cleanup() {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()
	list, _ := env.dc.ContainerList(ctx, client.ContainerListOptions{All: true})
	for _, c := range list.Items {
		for _, n := range c.Names {
			if strings.HasPrefix(strings.TrimPrefix(n, "/"), env.prefix+"-") && strings.TrimPrefix(n, "/") != env.name("runner") {
				_, _ = env.dc.ContainerRemove(ctx, c.ID, client.ContainerRemoveOptions{Force: true, RemoveVolumes: true})
			}
		}
	}
	vols, _ := env.dc.VolumeList(ctx, client.VolumeListOptions{})
	for _, v := range vols.Items {
		if strings.HasPrefix(v.Name, env.prefix+"-") {
			_, _ = env.dc.VolumeRemove(ctx, v.Name, client.VolumeRemoveOptions{Force: true})
		}
	}
	nets, _ := env.dc.NetworkList(ctx, client.NetworkListOptions{})
	for _, n := range nets.Items {
		if strings.HasPrefix(n.Name, env.prefix+"-") && n.Name != env.net {
			_, _ = env.dc.NetworkRemove(ctx, n.Name, client.NetworkRemoveOptions{})
		}
	}
}

func (env *itEnv) op(op *agentv1.Operation) *agentv1.OperationResult {
	env.t.Helper()
	op.OperationId = "it-" + randHex()
	op.DeadlineUnixMs = time.Now().Add(time.Minute).UnixMilli()
	res, rej := env.h.do(op)
	if rej != nil {
		env.t.Fatalf("rejected: %v", rej)
	}
	return res
}

func repoParams(env *itEnv) *agentv1.RestoreRepository {
	return &agentv1.RestoreRepository{Url: env.url, Password: itPW}
}

func snapshotID(t *testing.T, out string) string {
	t.Helper()
	var snaps []struct {
		ID string `json:"id"`
	}
	if err := json.Unmarshal([]byte(out), &snaps); err != nil || len(snaps) == 0 {
		t.Fatalf("snapshots: %v %q", err, out)
	}
	return snaps[len(snaps)-1].ID
}

func TestIntegrationRestore(t *testing.T) {
	env := setupIT(t)
	ctx := env.ctx
	dc := env.dc

	// ---- Fixture: a volume and a bind folder, backed up like a stage 6 data snapshot.
	src := env.name("src")
	if _, err := dc.VolumeCreate(ctx, client.VolumeCreateOptions{Name: src}); err != nil {
		t.Fatal(err)
	}
	fill := `chown 999:999 /v && chmod 700 /v && mkdir -p /v/sub && echo one > /v/a.txt && chown 1234:5678 /v/a.txt && chmod 640 /v/a.txt
echo s > /v/sub/s && chmod 400 /v/sub/s && ln -s a.txt /v/link && echo g > /v/g && chown 1234:4321 /v/g && chmod 2755 /v/g
touch -d "2020-01-02 03:04:05" /v/sub/s`
	env.run(itAlpine, nil, []string{"sh", "-c", fill}, &container.HostConfig{Binds: []string{src + ":/v"}, NetworkMode: "none"}, false)
	// A host folder outside the runner's mounts (the runner counts as a running user).
	binds := os.Getenv("FW_IT_BINDS")
	if binds == "" {
		t.Fatal("FW_IT_BINDS not set")
	}
	bindDir := filepath.Join(binds, "bind") // created by the first legacy bind
	// A host folder gets no setuid/setgid file from a copy (stage 10 point 29): the bind
	// fixture keeps a setgid directory only; a second folder holds the setgid file.
	bindFill := strings.Replace(fill, "chmod 2755 /v/g", "chmod 755 /v/g && mkdir /v/shared && chmod 2775 /v/shared", 1)
	env.run(itAlpine, nil, []string{"sh", "-c", bindFill}, &container.HostConfig{Binds: []string{bindDir + ":/v"}, NetworkMode: "none"}, false)
	setgidDir := filepath.Join(binds, "setgid")
	env.run(itAlpine, nil, []string{"sh", "-c", fill}, &container.HostConfig{Binds: []string{setgidDir + ":/v"}, NetworkMode: "none"}, false)
	wantVol, wantBind := env.manifest(src), env.manifest(bindDir)
	env.restic([]string{src + ":/data/volumes/" + src + ":ro", bindDir + ":/data/binds" + bindDir + ":ro",
		setgidDir + ":/data/binds" + setgidDir + ":ro"},
		"backup", "--host", "node-example", "--tag", "fw-kind=data", "/data")
	dataSnap := snapshotID(t, env.restic(nil, "snapshots", "--json", "--tag", "fw-kind=data"))

	t.Run("volume create", func(t *testing.T) {
		labels := map[string]string{inventory.LabelProject: env.name("proj"), inventory.LabelVolume: "dst"}
		p := &agentv1.RestoreVolumeCreateParams{Name: env.name("dst"), Labels: labels}
		mk := func() *agentv1.Operation {
			return &agentv1.Operation{Type: TypeVolumeCreate, TypedParams: &agentv1.Operation_RestoreVolumeCreate{RestoreVolumeCreate: p}}
		}
		if r := env.op(mk()); !r.GetRestoreVolumeCreate().GetCreated() {
			t.Fatalf("got %v", r)
		}
		if r := env.op(mk()); !r.GetRestoreVolumeCreate().GetExisted() {
			t.Fatalf("got %v", r)
		}
		p.DriverOpts = map[string]string{"type": "tmpfs", "device": "tmpfs"}
		if r := env.op(mk()); r.GetRestoreVolumeCreate().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_CONFLICT {
			t.Fatalf("got %v", r)
		}
	})

	t.Run("network create", func(t *testing.T) {
		p := &agentv1.RestoreNetworkCreateParams{Name: env.name("back"), Ipam: []*agentv1.IpamPool{{Subnet: "198.51.100.0/24"}},
			Labels: map[string]string{inventory.LabelProject: env.name("proj"), inventory.LabelNetwork: "back"}}
		mk := func() *agentv1.Operation {
			return &agentv1.Operation{Type: TypeNetworkCreate, TypedParams: &agentv1.Operation_RestoreNetworkCreate{RestoreNetworkCreate: p}}
		}
		if r := env.op(mk()); !r.GetRestoreNetworkCreate().GetCreated() {
			t.Fatalf("got %v", r)
		}
		if r := env.op(mk()); !r.GetRestoreNetworkCreate().GetExisted() {
			t.Fatalf("engine-chosen gateway must not be a difference: %v", r)
		}
		p.Ipam = []*agentv1.IpamPool{{Subnet: "203.0.113.0/24"}}
		if r := env.op(mk()); r.GetRestoreNetworkCreate().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_CONFLICT {
			t.Fatalf("got %v", r)
		}
		// Made by hand (no labels, Engine defaults for attachable and the IPAM driver):
		// existed, labels reported.
		plain := env.name("plain")
		if _, err := dc.NetworkCreate(ctx, plain, client.NetworkCreateOptions{Driver: "bridge"}); err != nil {
			t.Fatal(err)
		}
		r := env.op(&agentv1.Operation{Type: TypeNetworkCreate, TypedParams: &agentv1.Operation_RestoreNetworkCreate{
			RestoreNetworkCreate: &agentv1.RestoreNetworkCreateParams{Name: plain,
				Labels: map[string]string{inventory.LabelProject: env.name("proj"), inventory.LabelNetwork: "plain"}}}})
		if !r.GetRestoreNetworkCreate().GetExisted() || !r.GetRestoreNetworkCreate().GetLabelsDiffer() {
			t.Fatalf("got %v", r)
		}
	})

	dataOp := func(stack string, overwrite bool, items ...*agentv1.RestoreDataItem) *agentv1.Operation {
		return &agentv1.Operation{Type: TypeData, TypedParams: &agentv1.Operation_RestoreData{RestoreData: &agentv1.RestoreDataParams{
			Repository: repoParams(env), SnapshotId: dataSnap, StackKey: stack, Items: items, OverwriteNonempty: overwrite}}}
	}
	volItem := item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, src, env.name("dst"))

	t.Run("data into a new volume", func(t *testing.T) {
		r := env.op(dataOp("", false, volItem))
		if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
			t.Fatalf("got %v", r)
		}
		it := r.GetRestoreData().GetItems()[0]
		if !it.GetDone() || !it.GetWasEmpty() || it.GetFilesRestored() == 0 {
			t.Fatalf("item %v", it)
		}
		if got := env.manifest(env.name("dst")); got != wantVol {
			t.Fatalf("restored volume differs (root included):\nwant\n%s\ngot\n%s", wantVol, got)
		}
	})

	t.Run("data check writes nothing", func(t *testing.T) {
		vol := []string{env.name("dst") + ":/v"}
		env.run(itAlpine, nil, []string{"sh", "-c", "echo checked > /v/check.txt"},
			&container.HostConfig{Binds: vol, NetworkMode: "none"}, false)
		before := env.manifest(env.name("dst"))
		op := dataOp("", false, volItem)
		p := op.GetRestoreData()
		op.Type, op.TypedParams = TypeDataCheck, &agentv1.Operation_RestoreDataCheck{RestoreDataCheck: p}
		r := env.op(op)
		if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || r.GetRestoreDataCheck().GetItems()[0].GetWasEmpty() {
			t.Fatalf("got %v", r)
		}
		if got := env.manifest(env.name("dst")); got != before {
			t.Fatalf("the check changed the target:\nbefore\n%s\nafter\n%s", before, got)
		}
		env.run(itAlpine, nil, []string{"rm", "/v/check.txt"}, &container.HostConfig{Binds: vol, NetworkMode: "none"}, false)
	})

	t.Run("refusals", func(t *testing.T) {
		// Not empty any more: needs the confirmation.
		if r := env.op(dataOp("", false, volItem)); r.GetRestoreData().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_TARGET_NOT_EMPTY {
			t.Fatalf("got %v", r)
		}
		// Used by a running container, then by a stopped one outside the stack.
		user, err := dc.ContainerCreate(ctx, client.ContainerCreateOptions{Name: env.name("user"),
			Config:     &container.Config{Image: itBusy, Cmd: []string{"sleep", "600"}},
			HostConfig: &container.HostConfig{Binds: []string{env.name("dst") + ":/d"}, NetworkMode: "none"}})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := dc.ContainerStart(ctx, user.ID, client.ContainerStartOptions{}); err != nil {
			t.Fatal(err)
		}
		if r := env.op(dataOp("", true, volItem)); r.GetRestoreData().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_IN_USE {
			t.Fatalf("got %v", r)
		}
		zero := 0
		if _, err := dc.ContainerStop(ctx, user.ID, client.ContainerStopOptions{Timeout: &zero}); err != nil {
			t.Fatal(err)
		}
		if r := env.op(dataOp("", true, volItem)); r.GetRestoreData().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_USED_OUTSIDE_STACK {
			t.Fatalf("got %v", r)
		}
		// In place for that container's stack: allowed, and identical again after a change.
		env.run(itAlpine, nil, []string{"sh", "-c", "echo changed > /v/a.txt && echo extra > /v/extra && chmod 777 /v"},
			&container.HostConfig{Binds: []string{env.name("dst") + ":/v"}, NetworkMode: "none"}, false)
		r := env.op(dataOp("container:"+env.name("user"), true, volItem))
		if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || r.GetRestoreData().GetItems()[0].GetFilesDeleted() == 0 {
			t.Fatalf("got %v", r)
		}
		if got := env.manifest(env.name("dst")); got != wantVol {
			t.Fatalf("in-place restore differs:\n%s", got)
		}
		// A path that is not in the copy.
		r = env.op(dataOp("container:"+env.name("user"), true, item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, env.name("nope"), env.name("dst"))))
		if r.GetRestoreData().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_SOURCE_MISSING {
			t.Fatalf("got %v", r)
		}
		// Wrong password.
		op := dataOp("container:"+env.name("user"), true, volItem)
		op.GetRestoreData().Repository.Password = "test-only-wrong"
		if r := env.op(op); r.GetRestoreData().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_REPOSITORY {
			t.Fatalf("got %v", r)
		}
	})

	t.Run("bind folder in place", func(t *testing.T) {
		env.run(itAlpine, nil, []string{"sh", "-c", "echo changed > /v/a.txt && echo extra > /v/extra && rm /v/link && chmod 755 /v"},
			&container.HostConfig{Binds: []string{bindDir + ":/v"}, NetworkMode: "none"}, false)
		r := env.op(dataOp("", true, item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND, bindDir, "")))
		if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
			t.Fatalf("got %v", r)
		}
		if got := env.manifest(bindDir); got != wantBind {
			t.Fatalf("bind folder differs:\nwant\n%s\ngot\n%s", wantBind, got)
		}
	})

	t.Run("bind folder with a setgid file is refused", func(t *testing.T) {
		env.run(itAlpine, nil, []string{"sh", "-c", "echo changed > /v/a.txt"},
			&container.HostConfig{Binds: []string{setgidDir + ":/v"}, NetworkMode: "none"}, false)
		before := env.manifest(setgidDir)
		r := env.op(dataOp("", true, item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND, setgidDir, "")))
		if r.GetRestoreData().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_UNSUPPORTED_PATH ||
			!strings.HasSuffix(r.GetDetail(), "setuid_file") {
			t.Fatalf("got %v", r)
		}
		if got := env.manifest(setgidDir); got != before {
			t.Fatal("the refused folder was written")
		}
	})

	t.Run("restart policy", func(t *testing.T) {
		c, err := dc.ContainerCreate(ctx, client.ContainerCreateOptions{Name: env.name("pol"),
			Config:     &container.Config{Image: itBusy, Cmd: []string{"sleep", "600"}},
			HostConfig: &container.HostConfig{RestartPolicy: container.RestartPolicy{Name: "on-failure", MaximumRetryCount: 4}, NetworkMode: "none"}})
		if err != nil {
			t.Fatal(err)
		}
		key := "container:" + env.name("pol")
		r := env.op(&agentv1.Operation{Type: TypeRestartPolicy, TypedParams: &agentv1.Operation_RestoreRestartPolicy{
			RestoreRestartPolicy: &agentv1.RestoreRestartPolicyParams{StackKey: key, Action: agentv1.RestorePolicyAction_RESTORE_POLICY_ACTION_SET_NO}}})
		prev := r.GetRestoreRestartPolicy().GetPrevious()
		if len(prev) != 1 || prev[0].GetName() != "on-failure" || prev[0].GetMaxRetries() != 4 {
			t.Fatalf("got %v", r)
		}
		in, _ := dc.ContainerInspect(ctx, c.ID, client.ContainerInspectOptions{})
		if in.Container.HostConfig.RestartPolicy.Name != container.RestartPolicyDisabled {
			t.Fatalf("policy %v", in.Container.HostConfig.RestartPolicy)
		}
		env.op(&agentv1.Operation{Type: TypeRestartPolicy, TypedParams: &agentv1.Operation_RestoreRestartPolicy{
			RestoreRestartPolicy: &agentv1.RestoreRestartPolicyParams{StackKey: key, Action: agentv1.RestorePolicyAction_RESTORE_POLICY_ACTION_RESTORE,
				Policies: prev}}})
		in, _ = dc.ContainerInspect(ctx, c.ID, client.ContainerInspectOptions{})
		if p := in.Container.HostConfig.RestartPolicy; p.Name != "on-failure" || p.MaximumRetryCount != 4 {
			t.Fatalf("policy %v", p)
		}
	})

	// ---- Metadata snapshot with a definition bundle.
	project := env.name("proj")
	wd := filepath.Join(env.work, "proj-restored")
	composeYAML := "services:\n  app:\n    image: " + itBusy + "\n    command: [\"sleep\", \"600\"]\n    network_mode: none\n    environment:\n      GREETING: ${GREETING}\n"
	desc := []map[string]any{
		{"Name": project + "-app-1", "Image": "sha256:" + strings.Repeat("0", 64),
			"Config": map[string]any{"Image": itBusy, "Cmd": []string{"sleep", "600"}, "Labels": map[string]string{
				inventory.LabelProject: project, inventory.LabelService: "app", inventory.LabelOneoff: "False"}},
			"HostConfig": map[string]any{"NetworkMode": "none", "RestartPolicy": map[string]any{"Name": "unless-stopped"}}},
	}
	bundle := map[string]any{"format": 1, "portainer": nil, "docker": map[string]any{"containers": desc, "volumes": []any{}, "networks": []any{}},
		"compose": map[string]any{"working_dir": wd, "config_files": []string{wd + "/compose.yaml"}, "environment_file": "",
			"missing_files": []string{}, "files": []map[string]string{
				{"path": wd + "/compose.yaml", "role": "compose", "content_b64": base64.StdEncoding.EncodeToString([]byte(composeYAML))},
				{"path": wd + "/.env", "role": "dotenv", "content_b64": base64.StdEncoding.EncodeToString([]byte("GREETING=test-only-hello\n"))},
			}}}
	metaDir := filepath.Join(env.work, "meta", "ferryway", "definition")
	if err := os.MkdirAll(metaDir, 0o755); err != nil {
		t.Fatal(err)
	}
	b, _ := json.Marshal(bundle)
	if err := os.WriteFile(filepath.Join(metaDir, "bundle.json"), b, 0o644); err != nil {
		t.Fatal(err)
	}
	env.restic([]string{filepath.Join(env.work, "meta", "ferryway") + ":/ferryway:ro"}, "backup", "--host", "node-example", "--tag", "fw-kind=meta", "/ferryway")
	metaSnap := snapshotID(t, env.restic(nil, "snapshots", "--json", "--tag", "fw-kind=meta"))

	t.Run("images check", func(t *testing.T) {
		r := env.op(&agentv1.Operation{Type: TypeImagesCheck, TypedParams: &agentv1.Operation_RestoreImagesCheck{
			RestoreImagesCheck: &agentv1.RestoreImagesCheckParams{Repository: repoParams(env), MetaSnapshotId: metaSnap}}})
		ims := r.GetRestoreImagesCheck().GetImages()
		if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || len(ims) != 1 ||
			ims[0].GetState() != agentv1.RestoreImageState_RESTORE_IMAGE_STATE_PRESENT {
			t.Fatalf("got %v", r)
		}
		// The data snapshot has no definition.
		r = env.op(&agentv1.Operation{Type: TypeImagesCheck, TypedParams: &agentv1.Operation_RestoreImagesCheck{
			RestoreImagesCheck: &agentv1.RestoreImagesCheckParams{Repository: repoParams(env), MetaSnapshotId: dataSnap}}})
		if r.GetRestoreImagesCheck().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_DEFINITION_MISSING {
			t.Fatalf("got %v", r)
		}
	})

	recreate := func(source agentv1.RestoreDefinitionSource) *agentv1.OperationResult {
		return env.op(&agentv1.Operation{Type: TypeStackRecreate, TypedParams: &agentv1.Operation_RestoreStackRecreate{
			RestoreStackRecreate: &agentv1.RestoreStackRecreateParams{Repository: repoParams(env), MetaSnapshotId: metaSnap,
				Source: source, HealthTimeoutS: 60}}})
	}

	t.Run("recreate from the description", func(t *testing.T) {
		r := recreate(agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION)
		rr := r.GetRestoreStackRecreate()
		if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || rr.GetStackKey() != "compose:"+project ||
			len(rr.GetContainers()) != 1 || !rr.GetContainers()[0].GetUp() {
			t.Fatalf("got %v", r)
		}
		in, err := dc.ContainerInspect(ctx, project+"-app-1", client.ContainerInspectOptions{})
		if err != nil || in.Container.HostConfig.RestartPolicy.Name != "unless-stopped" || in.Container.Config.Labels[inventory.LabelProject] != project {
			t.Fatalf("recreated container: %v %+v", err, in.Container.HostConfig.RestartPolicy)
		}
		// The stack exists now: a second recreate is refused.
		if r := recreate(agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION); r.GetRestoreStackRecreate().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_STACK_EXISTS {
			t.Fatalf("got %v", r)
		}
		_, _ = dc.ContainerRemove(ctx, project+"-app-1", client.ContainerRemoveOptions{Force: true})
	})

	t.Run("recreate with Compose", func(t *testing.T) {
		if os.Getenv("FW_IT_COMPOSE") == "" {
			t.Skip("FW_IT_COMPOSE not set")
		}
		r := recreate(agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_COMPOSE_FILES)
		rr := r.GetRestoreStackRecreate()
		if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || len(rr.GetFilesWritten()) != 2 ||
			len(rr.GetContainers()) != 1 || !rr.GetContainers()[0].GetUp() {
			t.Fatalf("got %v", r)
		}
		got, err := os.ReadFile(filepath.Join(wd, "compose.yaml"))
		if err != nil || string(got) != composeYAML {
			t.Fatalf("compose file: %v", err)
		}
		in, err := dc.ContainerInspect(ctx, project+"-app-1", client.ContainerInspectOptions{})
		if err != nil || in.Container.Config.Labels[inventory.LabelWorkingDir] != wd || !containsEnv(in.Container.Config.Env, "GREETING=test-only-hello") {
			t.Fatalf("container from Compose: %v %v", err, in.Container.Config.Labels)
		}
		_, _ = dc.ContainerRemove(ctx, project+"-app-1", client.ContainerRemoveOptions{Force: true})
		// The files are there now: the same files again are unchanged, a different one needs the confirmation.
		if err := os.WriteFile(filepath.Join(wd, ".env"), []byte("GREETING=edited\n"), 0o600); err != nil {
			t.Fatal(err)
		}
		r = recreate(agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_COMPOSE_FILES)
		rr = r.GetRestoreStackRecreate()
		if rr.GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_FILES_DIFFER || len(rr.GetFilesDiffer()) != 1 || len(rr.GetFilesUnchanged()) != 1 {
			t.Fatalf("got %v", r)
		}
	})

	t.Run("pull test against an unreachable registry", func(t *testing.T) {
		d := &Description{Containers: []DescContainer{{Name: env.name("x"), Config: &container.Config{Image: "127.0.0.1:9/wa10-it/none:1"},
			HostConfig: &container.HostConfig{}}}}
		for _, pull := range []bool{false, true} {
			st := env.e.checkImages(ctx, d, pull)
			if len(st) != 1 || st[0].GetState() != agentv1.RestoreImageState_RESTORE_IMAGE_STATE_UNAVAILABLE || st[0].GetReason() != "unreachable" {
				t.Fatalf("pull=%v: %v", pull, st)
			}
		}
	})

	t.Run("recreate from a real description", func(t *testing.T) {
		// Fixture: a user network with an alias and a fixed address, a healthcheck, a restart
		// policy, a published port, and a sidecar in the first container's network namespace.
		fx := env.name("fx")
		netName := fx + "-net"
		if _, err := dc.NetworkCreate(ctx, netName, client.NetworkCreateOptions{Driver: "bridge",
			IPAM: &network.IPAM{Config: []network.IPAMConfig{{Subnet: netip.MustParsePrefix("203.0.113.0/24")}}}}); err != nil {
			t.Fatal(err)
		}
		labels := func(svc, dep string) map[string]string {
			return map[string]string{inventory.LabelProject: fx, inventory.LabelService: svc, inventory.LabelOneoff: "False",
				inventory.LabelDependsOn: dep}
		}
		web, err := dc.ContainerCreate(ctx, client.ContainerCreateOptions{Name: fx + "-web-1",
			Config: &container.Config{Image: itBusy, Cmd: []string{"sleep", "600"}, Labels: labels("web", ""), Env: []string{"WA10=1"},
				Healthcheck: &container.HealthConfig{Test: []string{"CMD", "true"}, Interval: time.Second, StartPeriod: time.Second}},
			HostConfig: &container.HostConfig{NetworkMode: container.NetworkMode(netName),
				RestartPolicy: container.RestartPolicy{Name: "unless-stopped"}},
			NetworkingConfig: &network.NetworkingConfig{EndpointsConfig: map[string]*network.EndpointSettings{netName: {
				Aliases: []string{"web"}, IPAMConfig: &network.EndpointIPAMConfig{IPv4Address: netip.MustParseAddr("203.0.113.10")}}}}})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := dc.ContainerStart(ctx, web.ID, client.ContainerStartOptions{}); err != nil {
			t.Fatal(err)
		}
		side, err := dc.ContainerCreate(ctx, client.ContainerCreateOptions{Name: fx + "-side-1",
			Config:     &container.Config{Image: itBusy, Cmd: []string{"sleep", "600"}, Labels: labels("side", "web:service_healthy:false")},
			HostConfig: &container.HostConfig{NetworkMode: container.NetworkMode("container:" + web.ID)}})
		if err != nil {
			t.Fatal(err)
		}
		if _, err := dc.ContainerStart(ctx, side.ID, client.ContainerStartOptions{}); err != nil {
			t.Fatal(err)
		}
		describe := func() []byte {
			ids := map[string]string{}
			var raws [][]byte
			for _, n := range []string{fx + "-side-1", fx + "-web-1"} {
				in, err := dc.ContainerInspect(ctx, n, client.ContainerInspectOptions{})
				if err != nil {
					t.Fatal(err)
				}
				ids[in.Container.ID] = n
				raws = append(raws, in.Raw)
			}
			d := &definition.Description{}
			for _, raw := range raws {
				obj, err := definition.DescribeContainer(raw, ids)
				if err != nil {
					t.Fatal(err)
				}
				d.Containers = append(d.Containers, obj)
			}
			b, err := d.Marshal()
			if err != nil {
				t.Fatal(err)
			}
			return b
		}
		before := describe()
		fxBundle, _ := json.Marshal(map[string]any{"format": 1, "compose": nil, "portainer": nil, "docker": json.RawMessage(before)})
		fxMeta := filepath.Join(env.work, "meta-fx", "ferryway", "definition")
		if err := os.MkdirAll(fxMeta, 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(fxMeta, "bundle.json"), fxBundle, 0o644); err != nil {
			t.Fatal(err)
		}
		env.restic([]string{filepath.Join(env.work, "meta-fx", "ferryway") + ":/ferryway:ro"}, "backup", "--host", "node-example",
			"--tag", "fw-kind=meta,fw-op=fx", "/ferryway")
		fxSnap := snapshotID(t, env.restic(nil, "snapshots", "--json", "--tag", "fw-op=fx"))
		for _, id := range []string{side.ID, web.ID} {
			if _, err := dc.ContainerRemove(ctx, id, client.ContainerRemoveOptions{Force: true}); err != nil {
				t.Fatal(err)
			}
		}
		r := env.op(&agentv1.Operation{Type: TypeStackRecreate, TypedParams: &agentv1.Operation_RestoreStackRecreate{
			RestoreStackRecreate: &agentv1.RestoreStackRecreateParams{Repository: repoParams(env), MetaSnapshotId: fxSnap,
				Source: agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION, HealthTimeoutS: 60}}})
		if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
			t.Fatalf("got %v", r)
		}
		for _, im := range r.GetRestoreStackRecreate().GetImages() {
			if im.GetState() != agentv1.RestoreImageState_RESTORE_IMAGE_STATE_PRESENT || im.GetDiffersFromCopy() {
				t.Fatalf("same node, same image: %v", im)
			}
		}
		after := describe()
		if !bytes.Equal(before, after) {
			t.Fatalf("description changed by the recreate:\nbefore %s\nafter  %s", before, after)
		}
	})

	t.Run("cancel and timeout with the repository stalled", func(t *testing.T) {
		// The repository server is paused: restic hangs on its first request. A cancel sends
		// SIGINT to the service container, whose helper interrupts restic: the result must
		// come well inside the stop grace (so not from the SIGKILL path), and the container
		// is removed. A timeout takes the same path.
		svcLeft := func() (left []string, networked bool) {
			list, _ := dc.ContainerList(ctx, client.ContainerListOptions{All: true})
			for _, c := range list.Items {
				for _, n := range c.Names {
					if strings.HasPrefix(strings.TrimPrefix(n, "/"), env.name("svc-")) {
						left = append(left, n)
						networked = networked || c.HostConfig.NetworkMode != "none"
					}
				}
			}
			return left, networked
		}
		rc := env.name("rclone")
		if _, err := dc.ContainerPause(ctx, rc, client.ContainerPauseOptions{}); err != nil {
			t.Fatal(err)
		}
		defer func() { _, _ = dc.ContainerUnpause(context.Background(), rc, client.ContainerUnpauseOptions{}) }()
		const grace = 12 * time.Second
		env.e.StopGrace = grace
		defer func() { env.e.StopGrace = 0 }()
		target := env.name("stall")
		if _, err := dc.VolumeCreate(ctx, client.VolumeCreateOptions{Name: target}); err != nil {
			t.Fatal(err)
		}
		start := func(e *Executor, timeoutS uint32) (string, chan *agentv1.OperationResult) {
			op := dataOp("", false, item(agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, src, target))
			op.GetRestoreData().TimeoutS = timeoutS
			op.OperationId, op.DeadlineUnixMs = "it-"+randHex(), time.Now().Add(time.Minute).UnixMilli()
			out := make(chan *agentv1.OperationResult, 1)
			go e.Handle(ctx, op, func(f *agentv1.Frame) error {
				if r := f.GetOperationResult(); r != nil {
					out <- r
				}
				if rej := f.GetOperationRejected(); rej != nil {
					out <- &agentv1.OperationResult{OperationId: rej.GetOperationId(), Detail: "rejected: " + rej.GetDetail()}
				}
				return nil
			})
			return op.OperationId, out
		}
		result := func(out chan *agentv1.OperationResult) *agentv1.OperationResult {
			select {
			case r := <-out:
				return r
			case <-time.After(2 * time.Minute):
				t.Fatal("no result")
			}
			return nil
		}

		id, out := start(env.e, 0)
		for i := 0; ; i++ { // until the service container that reaches the repository runs
			if _, networked := svcLeft(); networked {
				break
			}
			if i == 120 {
				t.Fatal("no service container reached the repository")
			}
			time.Sleep(250 * time.Millisecond)
		}
		time.Sleep(2 * time.Second) // restic is waiting on the paused server
		t0 := time.Now()
		env.e.Cancel(id)
		r := result(out)
		if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED ||
			r.GetRestoreData().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_CANCELLED {
			t.Fatalf("got %v", r)
		}
		if took := time.Since(t0); took >= grace {
			t.Fatalf("cancel took %v: the helper did not stop on SIGINT", took)
		}
		if left, _ := svcLeft(); len(left) > 0 {
			t.Fatalf("service containers left after cancel: %v", left)
		}

		t0 = time.Now()
		_, out = start(env.e, 5)
		r = result(out)
		if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_TIMED_OUT ||
			r.GetRestoreData().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_TIMED_OUT {
			t.Fatalf("got %v", r)
		}
		if took := time.Since(t0); took >= 5*time.Second+grace {
			t.Fatalf("timeout took %v: the helper did not stop on SIGINT", took)
		}
		if left, _ := svcLeft(); len(left) > 0 {
			t.Fatalf("service containers left after timeout: %v", left)
		}

		// A service container that ignores SIGINT: killed and removed after the grace.
		deaf := &Executor{API: env.e.API, Scanner: env.e.Scanner, Identity: env.e.Identity, Log: env.e.Log,
			HelperImage: itRestic, HelperCmd: []string{"/bin/sh", "-c", "trap '' INT; while :; do sleep 1; done"},
			NamePrefix: env.e.NamePrefix, StopGrace: 2 * time.Second}
		id, out = start(deaf, 0)
		for i := 0; ; i++ {
			if left, _ := svcLeft(); len(left) > 0 {
				break
			}
			if i == 120 {
				t.Fatal("no service container started")
			}
			time.Sleep(250 * time.Millisecond)
		}
		time.Sleep(time.Second)
		t0 = time.Now()
		deaf.Cancel(id)
		r = result(out)
		took := time.Since(t0)
		if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED || took < 2*time.Second || took > 45*time.Second {
			t.Fatalf("got %v after %v", r, took)
		}
		if left, _ := svcLeft(); len(left) > 0 {
			t.Fatalf("service container left after the grace: %v", left)
		}
	})

	// No service container is left behind.
	list, _ := dc.ContainerList(ctx, client.ContainerListOptions{All: true})
	for _, c := range list.Items {
		for _, n := range c.Names {
			if strings.HasPrefix(strings.TrimPrefix(n, "/"), env.name("svc-")) {
				t.Errorf("service container left: %s", n)
			}
		}
	}
}

func containsEnv(env []string, kv string) bool {
	for _, e := range env {
		if e == kv {
			return true
		}
	}
	return false
}
