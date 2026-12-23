//go:build integration

// Integration test of the phase 2 operations against a real Docker Engine. Run by
// "./dev go-it-migration": a privileged Docker-in-Docker engine (FW_IT_DIND: 28.0.4 by default,
// 29.10.0 too) runs this compiled test in a container labelled as the agent, with the Engine
// socket, on a private network, and with a work directory at the same path. Macvlan parents,
// listeners, images and restart policies all stay inside that engine. The same binary is the
// helper of the service containers (restic/restic:0.20.0 with the binary mounted read-only:
// "migration-helper" and "image-relay" are handled in TestMain). The repository is served by
// rclone serve restic over TLS with client certificates. Every Docker object is named
// $FW_IT_PREFIX-*; the engine is removed at the end. All values are invented.
package migration

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/rand"
	"encoding/hex"
	"encoding/pem"
	"fmt"
	"log/slog"
	"net/netip"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/moby/moby/api/pkg/stdcopy"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/api/types/network"
	"github.com/moby/moby/client"
	"google.golang.org/protobuf/encoding/protojson"
	"google.golang.org/protobuf/proto"

	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/restore"
	"ferryway/agent/internal/state"
	"ferryway/agent/internal/testpki"
)

const (
	itRestic = "restic/restic:0.20.0"
	itRclone = "rclone/rclone:1.76.1"
	itAlpine = "alpine:3.22"
	itBusy   = "busybox:1.37"
	itPW     = "test-only-it-password"
	itStack  = "0193b8a0-0000-7000-8000-00000000000c"
)

func TestMain(m *testing.M) {
	if len(os.Args) > 1 {
		switch os.Args[1] {
		case HelperCommand:
			os.Exit(HelperMain(os.Args[2:], os.Stdin, os.Stdout, os.Stderr))
		case RelayCommand:
			os.Exit(RelayMain(os.Args[2:], os.Stdout, os.Stderr))
		}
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
	r      *restore.Executor
	o      *Ops
}

func (env *itEnv) name(s string) string { return env.prefix + "-" + s }

func randHex() string {
	var b [4]byte
	_, _ = rand.Read(b[:])
	return hex.EncodeToString(b[:])
}

// run runs a container to completion and returns its stdout.
func (env *itEnv) run(image string, cmd []string, hc *container.HostConfig, allowFail bool) (string, int64) {
	env.t.Helper()
	if hc == nil {
		hc = &container.HostConfig{}
	}
	if hc.NetworkMode == "" {
		hc.NetworkMode = container.NetworkMode(env.net)
	}
	c, err := env.dc.ContainerCreate(env.ctx, client.ContainerCreateOptions{Name: env.name("run-" + randHex()),
		Config: &container.Config{Image: image, Cmd: cmd, Env: []string{"RESTIC_PASSWORD=" + itPW}}, HostConfig: hc})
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

// service creates and starts a long-running container of a stack.
func (env *itEnv) service(name string, cfg *container.Config, hc *container.HostConfig, nc *network.NetworkingConfig) string {
	env.t.Helper()
	c, err := env.dc.ContainerCreate(env.ctx, client.ContainerCreateOptions{Name: name, Config: cfg, HostConfig: hc, NetworkingConfig: nc})
	if err != nil {
		env.t.Fatalf("create %s: %v", name, err)
	}
	if _, err := env.dc.ContainerStart(env.ctx, c.ID, client.ContainerStartOptions{}); err != nil {
		env.t.Fatalf("start %s: %v", name, err)
	}
	return c.ID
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
		t.Skip("FW_IT_WORK not set (run ./dev go-it-migration)")
	}
	prefix := os.Getenv("FW_IT_PREFIX")
	if prefix == "" || !regexp.MustCompile(`^[a-z0-9][a-z0-9-]{2,30}$`).MatchString(prefix) {
		t.Fatal("FW_IT_PREFIX must name every test object")
	}
	dc, err := client.New(client.FromEnv)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 18*time.Minute)
	t.Cleanup(cancel)
	env := &itEnv{t: t, ctx: ctx, dc: dc, prefix: prefix, net: prefix + "-net", work: work, pki: filepath.Join(work, "pki")}
	if err := os.MkdirAll(env.pki, 0o755); err != nil {
		t.Fatal(err)
	}
	ca := testpki.NewCA(t)
	server := ca.ServerCert(t, env.name("rclone"), "slow.example.test")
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

	repoVol := env.name("repo")
	if _, err := dc.VolumeCreate(ctx, client.VolumeCreateOptions{Name: repoVol}); err != nil {
		t.Fatal(err)
	}
	env.service(env.name("rclone"), &container.Config{Image: itRclone, Cmd: []string{"serve", "restic", "--addr", ":8443",
		"--cert", "/pki/server.pem", "--key", "/pki/server.key", "--client-ca", "/pki/ca.pem", "/data"}},
		&container.HostConfig{NetworkMode: container.NetworkMode(env.net), Binds: []string{env.pki + ":/pki:ro", repoVol + ":/data"}}, nil)
	env.url = "rest:https://" + env.name("rclone") + ":8443/repo/0193b8a0-0000-7000-8000-00000000000a/0193b8a0-0000-7000-8000-00000000000b/"
	for i := 0; ; i++ {
		if _, code := env.run(itRestic, []string{"-r", env.url, "--cacert", "/pki/ca.pem", "--tls-client-cert", "/pki/client.pem",
			"--no-cache", "init"}, &container.HostConfig{Binds: []string{env.pki + ":/pki:ro"}}, true); code == 0 {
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
	scanner := &inventory.Scanner{API: dc, Hostname: os.Hostname}
	log := slog.New(slog.NewTextHandler(os.Stderr, nil))
	env.r = &restore.Executor{API: dc, Scanner: scanner, Log: log, StateDir: filepath.Join(work, "state"),
		Identity: func() (*state.Identity, error) {
			return &state.Identity{NodeID: "node-example", Key: nodeKey, Cert: nodeCert, CertPEM: testpki.CertPEM(nodeCert), CA: ca.Cert}, nil
		},
		Poll: 200 * time.Millisecond, Stability: time.Second}
	if err := os.MkdirAll(env.r.StateDir, 0o700); err != nil {
		t.Fatal(err)
	}
	env.o = &Ops{R: env.r, API: dc, Scanner: scanner, Log: log, NodeID: func() string { return "node-example" },
		HelperImage:  itRestic,
		HelperCmd:    []string{exe, HelperCommand, "-restic", "/usr/bin/restic"},
		HelperMounts: []mount.Mount{{Type: mount.TypeBind, Source: filepath.Dir(exe), Target: filepath.Dir(exe), ReadOnly: true}},
		NamePrefix:   env.name("svc-")}
	env.o.Register()
	return env
}

func (env *itEnv) do(op *agentv1.Operation) *agentv1.OperationResult {
	env.t.Helper()
	op.OperationId = "it-" + randHex()
	op.DeadlineUnixMs = time.Now().Add(time.Minute).UnixMilli()
	var res *agentv1.OperationResult
	var rej *agentv1.OperationRejected
	env.r.Handle(env.ctx, op, func(f *agentv1.Frame) error {
		if r := f.GetOperationResult(); r != nil && r.GetOperationId() == op.OperationId {
			res = r
		}
		if r := f.GetOperationRejected(); r != nil && r.GetOperationId() == op.OperationId {
			rej = r
		}
		return nil
	})
	if rej != nil {
		env.t.Fatalf("%s rejected: %v", op.GetType(), rej)
	}
	if res == nil {
		env.t.Fatalf("%s: no result", op.GetType())
	}
	if b, _ := protojson.Marshal(res); bytes.Contains(b, []byte(itPW)) {
		env.t.Fatal("password in a result")
	}
	return res
}

func protoClone(p *agentv1.RestoreNetworkCreateParams) *agentv1.RestoreNetworkCreateParams {
	return proto.Clone(p).(*agentv1.RestoreNetworkCreateParams)
}

func ok(t *testing.T, res *agentv1.OperationResult) {
	t.Helper()
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
		b, _ := protojson.Marshal(res)
		t.Fatalf("not succeeded: %s", b)
	}
}

func (env *itEnv) repo() *agentv1.RestoreRepository {
	return &agentv1.RestoreRepository{Url: env.url, Password: itPW}
}

func composeLabels(project, service string) map[string]string {
	return map[string]string{inventory.LabelProject: project, inventory.LabelService: service,
		inventory.LabelContainerNumber: "1", inventory.LabelOneoff: "False"}
}

func TestIntegrationMigration(t *testing.T) {
	env := setupIT(t)
	info, err := env.dc.Info(env.ctx, client.InfoOptions{})
	if err != nil {
		t.Fatal(err)
	}
	platform := platformOf(info)
	t.Logf("engine %s, platform %s, driver %s", info.Info.ServerVersion, platform, info.Info.Driver)
	t.Run("images", func(t *testing.T) { testImages(t, env, platform) })
	t.Run("slow repository", func(t *testing.T) { testSlowRepository(t, env, platform) })
	t.Run("networks", func(t *testing.T) { testNetworks(t, env) })
	t.Run("stack", func(t *testing.T) { testStack(t, env) })
}

// ---------------------------------------------------------------- images (proof M6, agent point 15/16)

func testImages(t *testing.T, env *itEnv, platform string) {
	ctx, dc := env.ctx, env.dc
	ref := env.prefix + "/local-app:1"
	// A locally built image: a busybox container with a file, committed (never pullable).
	seed, err := dc.ContainerCreate(ctx, client.ContainerCreateOptions{Name: env.name("seed"),
		Config: &container.Config{Image: itBusy, Cmd: []string{"sh", "-c", "echo node-example > /etc/example-app"}}})
	if err != nil {
		t.Fatal(err)
	}
	wait := dc.ContainerWait(ctx, seed.ID, client.ContainerWaitOptions{Condition: container.WaitConditionNextExit})
	if _, err := dc.ContainerStart(ctx, seed.ID, client.ContainerStartOptions{}); err != nil {
		t.Fatal(err)
	}
	<-wait.Result
	if _, err := dc.ContainerCommit(ctx, seed.ID, client.ContainerCommitOptions{Reference: ref,
		Config: &container.Config{Cmd: []string{"sleep", "3600"}}}); err != nil {
		t.Fatal(err)
	}
	_, _ = dc.ContainerRemove(ctx, seed.ID, client.ContainerRemoveOptions{Force: true})
	project := env.name("img")
	appID := env.service(project+"-app-1", &container.Config{Image: ref, Labels: composeLabels(project, "app")},
		&container.HostConfig{NetworkMode: "none"}, nil)

	src := env.do(&agentv1.Operation{Type: TypeSourceCheck, TypedParams: &agentv1.Operation_MigrationSourceCheck{
		MigrationSourceCheck: &agentv1.MigrationSourceCheckParams{StackKey: "compose:" + project}}})
	ok(t, src)
	if f := src.GetMigrationSourceCheck().GetImages(); len(f) != 1 || f[0].GetReference() != ref || !f[0].GetMatchesContainers() ||
		f[0].GetSizeBytes() <= 0 || src.GetMigrationSourceCheck().GetPlatform() != platform {
		t.Fatalf("image facts %v", src.GetMigrationSourceCheck())
	}

	// Export: one snapshot, by reference, through the framed stream and image-relay.
	exp := env.do(&agentv1.Operation{Type: TypeImageExport, TypedParams: &agentv1.Operation_ImageExport{ImageExport: &agentv1.ImageExportParams{
		StackKey: "compose:" + project, StackId: itStack, Repository: env.repo(), References: []string{ref}, Platform: platform}}})
	ok(t, exp)
	ex := exp.GetImageExport().GetImages()[0]
	if ex.GetTarBytes() == 0 || len(ex.GetSha256()) != 64 || len(ex.GetSnapshotId()) != 64 || ex.GetImageId() == "" {
		t.Fatalf("export %v", ex)
	}
	tags, _ := env.run(itRestic, []string{"-r", env.url, "--cacert", "/pki/ca.pem", "--tls-client-cert", "/pki/client.pem", "--no-cache",
		"snapshots", "--json", "--tag", "fw-kind=image"}, &container.HostConfig{Binds: []string{env.pki + ":/pki:ro"}}, false)
	if !strings.Contains(tags, ex.GetSnapshotId()) || !strings.Contains(tags, "fw-stack="+itStack) ||
		!strings.Contains(tags, "/images/"+strings.TrimPrefix(ex.GetImageId(), "sha256:")+".tar") {
		t.Fatalf("snapshot %s", tags)
	}
	item := func(refs ...string) *agentv1.ImageImportItem {
		return &agentv1.ImageImportItem{SnapshotId: ex.GetSnapshotId(), SourceImageId: ex.GetImageId(), References: refs,
			TarBytes: ex.GetTarBytes(), Sha256: ex.GetSha256()}
	}
	imp := func(it *agentv1.ImageImportItem) *agentv1.OperationResult {
		return env.do(&agentv1.Operation{Type: TypeImageImport, TypedParams: &agentv1.Operation_ImageImport{ImageImport: &agentv1.ImageImportParams{
			Repository: env.repo(), Images: []*agentv1.ImageImportItem{it}, Platform: platform}}})
	}
	failure := func(r *agentv1.OperationResult) agentv1.MigrationFailure { return r.GetImageImport().GetFailure() }

	// Pass 1 refuses before anything is loaded.
	if r := imp(item(env.prefix + "/other:1")); failure(r) != agentv1.MigrationFailure_MIGRATION_FAILURE_UNEXPECTED_TAG {
		t.Fatalf("unexpected tag: %v", r)
	}
	bad := item(ref)
	bad.Sha256 = strings.Repeat("0", 64)
	if r := imp(bad); failure(r) != agentv1.MigrationFailure_MIGRATION_FAILURE_IMAGE_CORRUPT {
		t.Fatalf("corrupt: %v", r)
	}
	// The image itself, in use: recognised by content, nothing to do.
	ok(t, imp(item(ref)))
	// Another image under the reference: never moved while a container uses it, else only with
	// replace_tag.
	keep := env.prefix + "/keep:1"
	for _, tg := range []client.ImageTagOptions{{Source: ref, Target: keep}, {Source: itBusy, Target: ref}} {
		if _, err := dc.ImageTag(ctx, tg); err != nil {
			t.Fatal(err)
		}
	}
	if r := imp(item(ref)); failure(r) != agentv1.MigrationFailure_MIGRATION_FAILURE_TAG_IN_USE {
		t.Fatalf("in use: %v", r)
	}
	_, _ = dc.ContainerRemove(ctx, appID, client.ContainerRemoveOptions{Force: true})
	if r := imp(item(ref)); failure(r) != agentv1.MigrationFailure_MIGRATION_FAILURE_TAG_EXISTS {
		t.Fatalf("exists: %v", r)
	}
	// The arrival node: the image is gone; the import loads it and it runs.
	for _, name := range []string{ref, keep} {
		if _, err := dc.ImageRemove(ctx, name, client.ImageRemoveOptions{Force: true, PruneChildren: true}); err != nil {
			t.Fatal(err)
		}
	}
	r := imp(item(ref))
	ok(t, r)
	if got := r.GetImageImport().GetImages()[0]; !got.GetLoaded() || got.GetImageId() == "" {
		t.Fatalf("import %v", got)
	}
	if out, _ := env.run(ref, []string{"cat", "/etc/example-app"}, &container.HostConfig{NetworkMode: "none"}, false); strings.TrimSpace(out) != "node-example" {
		t.Fatalf("loaded image content %q", out)
	}
	// A repeat (phase B resume): the central sets replace_tag on its own references.
	again := item(ref)
	again.ReplaceTag = true
	ok(t, imp(again))

	// A tag rebuilt after the container was created names another image: refused.
	runID := env.service(project+"-app-2", &container.Config{Image: ref, Labels: composeLabels(project, "app")},
		&container.HostConfig{NetworkMode: "none"}, nil)
	defer dc.ContainerRemove(context.Background(), runID, client.ContainerRemoveOptions{Force: true})
	if _, err := dc.ContainerCommit(ctx, runID, client.ContainerCommitOptions{Reference: ref}); err != nil {
		t.Fatal(err)
	}
	src = env.do(&agentv1.Operation{Type: TypeSourceCheck, TypedParams: &agentv1.Operation_MigrationSourceCheck{
		MigrationSourceCheck: &agentv1.MigrationSourceCheckParams{StackKey: "compose:" + project}}})
	if src.GetMigrationSourceCheck().GetImages()[0].GetMatchesContainers() {
		t.Fatal("rebuilt tag reported as matching")
	}
	exp = env.do(&agentv1.Operation{Type: TypeImageExport, TypedParams: &agentv1.Operation_ImageExport{ImageExport: &agentv1.ImageExportParams{
		StackKey: "compose:" + project, StackId: itStack, Repository: env.repo(), References: []string{ref}, Platform: platform}}})
	if exp.GetImageExport().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_IMAGE_CHANGED_LOCALLY {
		t.Fatalf("rebuilt export %v", exp)
	}
}

// An image larger than the scan's 64 MB tmpfs goes to a repository slower than the Engine's
// stream: restic keeps several unfinished packs in its tmpfs meanwhile.
func testSlowRepository(t *testing.T, env *itEnv, platform string) {
	ctx, dc := env.ctx, env.dc
	const slow = "slow.example.test" // named in the certificate and on the network
	ref := env.prefix + "/large-app:1"
	seed, err := dc.ContainerCreate(ctx, client.ContainerCreateOptions{Name: env.name("seed-large"),
		Config:     &container.Config{Image: itBusy, Cmd: []string{"sh", "-c", "head -c 150000000 /dev/urandom > /blob"}},
		HostConfig: &container.HostConfig{NetworkMode: "none"}})
	if err != nil {
		t.Fatal(err)
	}
	wait := dc.ContainerWait(ctx, seed.ID, client.ContainerWaitOptions{Condition: container.WaitConditionNextExit})
	if _, err := dc.ContainerStart(ctx, seed.ID, client.ContainerStartOptions{}); err != nil {
		t.Fatal(err)
	}
	<-wait.Result
	if _, err := dc.ContainerCommit(ctx, seed.ID, client.ContainerCommitOptions{Reference: ref}); err != nil {
		t.Fatal(err)
	}
	_, _ = dc.ContainerRemove(ctx, seed.ID, client.ContainerRemoveOptions{Force: true})
	project := env.name("large")
	appID := env.service(project+"-app-1", &container.Config{Image: ref, Cmd: []string{"sleep", "3600"}, Labels: composeLabels(project, "app")},
		&container.HostConfig{NetworkMode: "none"}, nil)
	slowID := env.service(env.name("rclone-slow"), &container.Config{Image: itRclone, Cmd: []string{"serve", "restic", "--bwlimit", "5M",
		"--addr", ":8443", "--cert", "/pki/server.pem", "--key", "/pki/server.key", "--client-ca", "/pki/ca.pem", "/data"}},
		&container.HostConfig{NetworkMode: container.NetworkMode(env.net), Binds: []string{env.pki + ":/pki:ro", env.name("repo") + ":/data"}},
		&network.NetworkingConfig{EndpointsConfig: map[string]*network.EndpointSettings{env.net: {Aliases: []string{slow}}}})
	defer func() {
		for _, id := range []string{appID, slowID} {
			_, _ = dc.ContainerRemove(context.Background(), id, client.ContainerRemoveOptions{Force: true})
		}
		_, _ = dc.ImageRemove(context.Background(), ref, client.ImageRemoveOptions{Force: true, PruneChildren: true})
	}()
	repo := env.repo()
	repo.Url = strings.Replace(repo.Url, env.name("rclone"), slow, 1)
	start := time.Now()
	res := env.do(&agentv1.Operation{Type: TypeImageExport, TypedParams: &agentv1.Operation_ImageExport{ImageExport: &agentv1.ImageExportParams{
		StackKey: "compose:" + project, StackId: itStack, Repository: repo, References: []string{ref}, Platform: platform}}})
	t.Logf("export took %s", time.Since(start).Round(time.Second))
	ok(t, res)
	if ex := res.GetImageExport().GetImages()[0]; ex.GetTarBytes() < 150000000 || ex.GetDataAdded() < 150000000 {
		t.Fatalf("export %v", ex)
	}
	if time.Since(start) < 15*time.Second {
		t.Fatal("the repository was not slower than the stream: nothing proved")
	}
}

// ---------------------------------------------------------------- networks (proof M2, agent points 4-6)

func testNetworks(t *testing.T, env *itEnv) {
	ctx, dc := env.ctx, env.dc
	lan := env.name("lan")
	// An external macvlan on the engine's eth0 (inside the Docker-in-Docker container).
	v4 := true
	_, err := dc.NetworkCreate(ctx, lan, client.NetworkCreateOptions{Driver: "macvlan", EnableIPv4: &v4,
		Options: map[string]string{"parent": "eth0", "macvlan_mode": "bridge"}, Labels: map[string]string{"io.example.team": "ops"},
		IPAM: &network.IPAM{Config: []network.IPAMConfig{{Subnet: netip.MustParsePrefix("192.0.2.0/24"),
			Gateway: netip.MustParseAddr("192.0.2.1"), IPRange: netip.MustParsePrefix("192.0.2.64/27"),
			AuxAddress: map[string]netip.Addr{"router": netip.MustParseAddr("192.0.2.2")}}}}})
	if err != nil {
		t.Fatal(err)
	}
	project := env.name("net")
	if _, err := dc.NetworkCreate(ctx, project+"_default", client.NetworkCreateOptions{Driver: "bridge",
		Labels: map[string]string{inventory.LabelProject: project, inventory.LabelNetwork: "default"}}); err != nil {
		t.Fatal(err)
	}
	appID := env.service(project+"-app-1", &container.Config{Image: itBusy, Cmd: []string{"httpd", "-f", "-p", "80"},
		Labels: composeLabels(project, "app")}, &container.HostConfig{NetworkMode: container.NetworkMode(lan)},
		&network.NetworkingConfig{EndpointsConfig: map[string]*network.EndpointSettings{lan: {IPAMConfig: &network.EndpointIPAMConfig{
			IPv4Address: netip.MustParseAddr("192.0.2.50")}}}})
	if _, err := dc.NetworkConnect(ctx, project+"_default", client.NetworkConnectOptions{Container: appID}); err != nil {
		t.Fatal(err)
	}

	src := env.do(&agentv1.Operation{Type: TypeSourceCheck, TypedParams: &agentv1.Operation_MigrationSourceCheck{
		MigrationSourceCheck: &agentv1.MigrationSourceCheckParams{StackKey: "compose:" + project}}})
	ok(t, src)
	var spec *agentv1.RestoreNetworkCreateParams
	for _, n := range src.GetMigrationSourceCheck().GetNetworks() {
		switch n.GetSpec().GetName() {
		case lan:
			spec = n.GetSpec()
			if !n.GetExternal() {
				t.Fatal("macvlan not external")
			}
		case project + "_default":
			if n.GetExternal() {
				t.Fatal("project network external")
			}
		}
	}
	if spec == nil || spec.GetOptions()["parent"] != "eth0" || spec.EnableIpv4 == nil || !spec.GetEnableIpv4() ||
		len(spec.GetIpam()) != 1 || spec.GetIpam()[0].GetAuxAddresses()["router"] != "192.0.2.2" || spec.GetIpam()[0].GetIpRange() != "192.0.2.64/27" {
		t.Fatalf("spec %v", spec)
	}
	if fa := src.GetMigrationSourceCheck().GetFixedAddresses(); len(fa) != 1 || fa[0].GetIpv4() != "192.0.2.50" {
		t.Fatalf("fixed %v", fa)
	}

	// The arrival check sees the same network and its parent; another name on the same pool overlaps.
	clash := protoClone(spec)
	clash.Name = env.name("lan-b")
	chk := env.do(&agentv1.Operation{Type: TypeCheck, TypedParams: &agentv1.Operation_MigrationCheck{MigrationCheck: &agentv1.MigrationCheckParams{
		ProjectKey: "compose:" + env.name("arrival"),
		Networks:   []*agentv1.MigrationNetworkCheck{{Spec: spec, FixedIpv4: []string{"192.0.2.50"}}, {Spec: clash}}}}})
	ok(t, chk)
	ns := chk.GetMigrationCheck().GetNetworks()
	if ns[0].GetStatus() != agentv1.MigrationNetworkStatus_MIGRATION_NETWORK_STATUS_SAME ||
		ns[0].GetParentStatus() != agentv1.MigrationParentStatus_MIGRATION_PARENT_STATUS_PRESENT || !ns[0].GetAddressesProbeable() {
		t.Fatalf("same %v", ns[0])
	}
	if ns[1].GetStatus() != agentv1.MigrationNetworkStatus_MIGRATION_NETWORK_STATUS_SUBNET_OVERLAP || ns[1].GetOverlapsWith() != lan {
		t.Fatalf("overlap %v", ns[1])
	}
	if !chk.GetMigrationCheck().GetHostView() || !slices.Contains(chk.GetMigrationCheck().GetInterfaces(), "eth0") {
		t.Fatalf("host view %v", chk.GetMigrationCheck())
	}

	// The fixed address answers while the old container runs, not after its stop.
	probe := func() []*agentv1.AddressProbeAnswer {
		r := env.do(&agentv1.Operation{Type: TypeAddressProbe, TypedParams: &agentv1.Operation_NetworkAddressProbe{
			NetworkAddressProbe: &agentv1.NetworkAddressProbeParams{Network: lan, Ipv4: []string{"192.0.2.50", "192.0.2.51"}}}})
		ok(t, r)
		return r.GetNetworkAddressProbe().GetAnswers()
	}
	if a := probe(); !a[0].GetAnswered() || a[0].GetMac() == "" || a[1].GetAnswered() {
		t.Fatalf("running: %v", a)
	}
	if _, err := dc.ContainerStop(ctx, appID, client.ContainerStopOptions{}); err != nil {
		t.Fatal(err)
	}
	if a := probe(); a[0].GetAnswered() {
		t.Fatalf("stopped: %v", a)
	}

	// Recreated from the spec, the network is identical (driver, options, pools, auxiliary
	// addresses, IPv4 flag, labels): agent point 4.
	before, err := dc.NetworkInspect(ctx, lan, client.NetworkInspectOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := dc.ContainerRemove(ctx, appID, client.ContainerRemoveOptions{Force: true}); err != nil {
		t.Fatal(err)
	}
	if _, err := dc.NetworkRemove(ctx, lan, client.NetworkRemoveOptions{}); err != nil {
		t.Fatal(err)
	}
	cr := env.do(&agentv1.Operation{Type: restore.TypeNetworkCreate, TypedParams: &agentv1.Operation_RestoreNetworkCreate{RestoreNetworkCreate: spec}})
	ok(t, cr)
	if !cr.GetRestoreNetworkCreate().GetCreated() {
		t.Fatalf("create %v", cr)
	}
	after, err := dc.NetworkInspect(ctx, lan, client.NetworkInspectOptions{})
	if err != nil {
		t.Fatal(err)
	}
	b, a := before.Network, after.Network
	if a.Driver != b.Driver || a.EnableIPv4 != b.EnableIPv4 || a.EnableIPv6 != b.EnableIPv6 || a.Internal != b.Internal ||
		fmt.Sprint(a.Options) != fmt.Sprint(b.Options) || fmt.Sprint(a.Labels) != fmt.Sprint(b.Labels) ||
		fmt.Sprint(a.IPAM.Config) != fmt.Sprint(b.IPAM.Config) {
		t.Fatalf("recreated network differs:\nbefore %+v\nafter  %+v", b, a)
	}
	// And a second create of the same spec finds it equal.
	again := env.do(&agentv1.Operation{Type: restore.TypeNetworkCreate, TypedParams: &agentv1.Operation_RestoreNetworkCreate{RestoreNetworkCreate: spec}})
	if !again.GetRestoreNetworkCreate().GetExisted() || again.GetRestoreNetworkCreate().GetLabelsDiffer() {
		t.Fatalf("existed %v", again)
	}
}

// ---------------------------------------------------------------- stack (ports, names, sizes, policies, removal)

func testStack(t *testing.T, env *itEnv) {
	ctx, dc := env.ctx, env.dc
	project := env.name("web")
	data := project + "_data"
	if _, err := dc.VolumeCreate(ctx, client.VolumeCreateOptions{Name: data,
		Labels: map[string]string{inventory.LabelProject: project, inventory.LabelVolume: "data"}}); err != nil {
		t.Fatal(err)
	}
	env.run(itAlpine, []string{"sh", "-c", "head -c 1000 /dev/zero > /v/a && head -c 24 /dev/zero > /v/b && mkdir /v/d && ln -s a /v/d/l"},
		&container.HostConfig{Binds: []string{data + ":/v"}, NetworkMode: "none"}, false)
	bind := filepath.Join(env.work, "bindweb")
	if err := os.MkdirAll(bind, 0o755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(bind, "conf"), []byte("example\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	if _, err := dc.NetworkCreate(ctx, project+"_default", client.NetworkCreateOptions{Driver: "bridge",
		Labels: map[string]string{inventory.LabelProject: project, inventory.LabelNetwork: "default"}}); err != nil {
		t.Fatal(err)
	}
	port := func(p string) network.PortMap {
		return network.PortMap{network.MustParsePort("80/tcp"): {{HostPort: p}}}
	}
	env.service(project+"-web-1", &container.Config{Image: itBusy, Cmd: []string{"httpd", "-f", "-p", "80"},
		Labels: composeLabels(project, "web"), ExposedPorts: network.PortSet{network.MustParsePort("80/tcp"): {}}},
		&container.HostConfig{NetworkMode: container.NetworkMode(project + "_default"), PortBindings: port("18080"),
			RestartPolicy: container.RestartPolicy{Name: container.RestartPolicyAlways},
			Mounts: []mount.Mount{{Type: mount.TypeVolume, Source: data, Target: "/data"},
				{Type: mount.TypeBind, Source: bind, Target: "/conf", ReadOnly: true}}}, nil)
	// A stopped container with policy always that declares 18081 (comes back at a reboot).
	idle, err := dc.ContainerCreate(ctx, client.ContainerCreateOptions{Name: env.name("idle"),
		Config:     &container.Config{Image: itBusy, Cmd: []string{"httpd", "-f", "-p", "80"}, ExposedPorts: network.PortSet{network.MustParsePort("80/tcp"): {}}},
		HostConfig: &container.HostConfig{PortBindings: port("18081"), RestartPolicy: container.RestartPolicy{Name: container.RestartPolicyAlways}}})
	if err != nil {
		t.Fatal(err)
	}
	defer dc.ContainerRemove(context.Background(), idle.ID, client.ContainerRemoveOptions{Force: true})
	// A host process listening on 18083 (a host-network container: no declared port).
	hostID := env.service(env.name("hostnet"), &container.Config{Image: itBusy, Cmd: []string{"httpd", "-f", "-p", "18083"}},
		&container.HostConfig{NetworkMode: "host"}, nil)
	defer dc.ContainerRemove(context.Background(), hostID, client.ContainerRemoveOptions{Force: true})

	// Sizes on the old node: apparent sizes of the volume and the bind folder.
	src := env.do(&agentv1.Operation{Type: TypeSourceCheck, TypedParams: &agentv1.Operation_MigrationSourceCheck{
		MigrationSourceCheck: &agentv1.MigrationSourceCheckParams{StackKey: "compose:" + project, Volumes: []string{data}, Binds: []string{bind}}}})
	ok(t, src)
	items := src.GetMigrationSourceCheck().GetItems()
	if items[0].GetBytes() != 1024 || items[0].GetFiles() != 4 || !items[0].GetMeasured() || items[1].GetBytes() != 8 || items[1].GetIsFile() {
		t.Fatalf("sizes %v", items)
	}

	// The arrival check, run on this same engine: names, ports, volumes, binds, space.
	pp := func(ip string, p uint32) *agentv1.PublishedPort {
		return &agentv1.PublishedPort{HostIp: ip, HostPort: p, ContainerPort: 80, Protocol: "tcp"}
	}
	chk := env.do(&agentv1.Operation{Type: TypeCheck, TypedParams: &agentv1.Operation_MigrationCheck{MigrationCheck: &agentv1.MigrationCheckParams{
		ProjectKey: "compose:" + project, ContainerNames: []string{project + "-web-1", project + "-new-1"},
		Volumes:   []*agentv1.RestoreVolumeCreateParams{{Name: data}, {Name: env.name("fresh")}},
		BindPaths: []string{bind, filepath.Join(env.work, "none"), filepath.Join(bind, "conf")},
		Ports:     []*agentv1.PublishedPort{pp("", 18080), pp("", 18081), pp("", 18082), pp("", 18083), pp("198.51.100.9", 18084)},
		ImageRefs: []string{itBusy},
		Space: []*agentv1.MigrationSpaceItem{{Kind: "volume", Name: data, Bytes: 1024},
			{Kind: "bind", Name: filepath.Join(env.work, "none"), Bytes: 8}, {Kind: "image", Name: itBusy, Bytes: 4 << 20}}}}})
	ok(t, chk)
	c := chk.GetMigrationCheck()
	if !c.GetHostView() {
		t.Fatal("host view not readable")
	}
	holders := []agentv1.MigrationPortHolder{
		agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_CONTAINER_RUNNING,
		agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_CONTAINER_RESTARTS,
		agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_NONE,
		agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_LISTENER,
		agentv1.MigrationPortHolder_MIGRATION_PORT_HOLDER_ADDRESS_MISSING,
	}
	for i, h := range holders {
		if c.GetPorts()[i].GetHolder() != h {
			t.Errorf("port %d: %v, want %v", c.GetPorts()[i].GetPort().GetHostPort(), c.GetPorts()[i].GetHolder(), h)
		}
	}
	names := map[string]agentv1.MigrationNameStatus{}
	for _, n := range c.GetNames() {
		names[n.GetKind()+":"+n.GetName()] = n.GetStatus()
	}
	for k, want := range map[string]agentv1.MigrationNameStatus{
		"project:" + project:              agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_TAKEN,
		"container:" + project + "-web-1": agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_TAKEN,
		"container:" + project + "-new-1": agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_FREE,
		"volume:" + data:                  agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_VOLUME_NOT_EMPTY,
		"volume:" + env.name("fresh"):     agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_FREE,
	} {
		if names[k] != want {
			t.Errorf("%s: %v, want %v", k, names[k], want)
		}
	}
	paths := c.GetPaths()
	if paths[0].GetStatus() != agentv1.MigrationPathStatus_MIGRATION_PATH_STATUS_NON_EMPTY ||
		paths[1].GetStatus() != agentv1.MigrationPathStatus_MIGRATION_PATH_STATUS_ABSENT ||
		paths[2].GetStatus() != agentv1.MigrationPathStatus_MIGRATION_PATH_STATUS_FILE {
		t.Fatalf("paths %v", paths)
	}
	if im := c.GetImages()[0]; !im.GetPresent() || im.GetPresentImageId() == "" {
		t.Fatalf("image %v", im)
	}
	measured := 0
	for _, fs := range c.GetFilesystems() {
		if fs.GetMeasured() && fs.GetFreeBytes() > 0 {
			measured += len(fs.GetItems())
		}
	}
	if measured != 3 {
		t.Fatalf("filesystems %v", c.GetFilesystems())
	}
	if _, err := os.Stat(filepath.Join(env.work, "none")); err == nil {
		t.Fatal("the check created a path")
	}

	// C1: stop with RELOCATE and policy "no"; nothing runs and nothing comes back.
	stop := env.do(&agentv1.Operation{Type: restore.TypeStackStop, TypedParams: &agentv1.Operation_StackStop{StackStop: &agentv1.StackStopParams{
		StackKey: "compose:" + project, StackId: itStack, Purpose: agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RELOCATE, SetRestartPolicyNo: true}}})
	ok(t, stop)
	web, err := dc.ContainerInspect(ctx, project+"-web-1", client.ContainerInspectOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if web.Container.State.Running || web.Container.HostConfig.RestartPolicy.Name != container.RestartPolicyDisabled {
		t.Fatalf("after the stop: running %t policy %q", web.Container.State.Running, web.Container.HostConfig.RestartPolicy.Name)
	}

	// Phase D: stack.remove with the hold removes the container, the volume and the project
	// network; the bind folder and the image stay.
	rmOp := func() *agentv1.OperationResult {
		return env.do(&agentv1.Operation{Type: TypeStackRemove, TypedParams: &agentv1.Operation_StackRemove{StackRemove: &agentv1.StackRemoveParams{
			StackKey: "compose:" + project, StackId: itStack, HoldOperationId: stop.GetOperationId(), Volumes: []string{data},
			RemoveProjectNetworks: true}}})
	}
	rm := rmOp()
	ok(t, rm)
	states := map[string]agentv1.RemovedState{}
	for _, o := range rm.GetStackRemove().GetObjects() {
		states[o.GetKind()+":"+o.GetName()] = o.GetState()
	}
	for _, k := range []string{"container:" + project + "-web-1", "volume:" + data, "network:" + project + "_default"} {
		if states[k] != agentv1.RemovedState_REMOVED_STATE_REMOVED {
			t.Errorf("%s: %v", k, states[k])
		}
	}
	if !rm.GetStackRemove().GetHoldReleased() || env.r.Held("compose:"+project) {
		t.Fatalf("hold not released: %v", rm)
	}
	if _, err := os.Stat(filepath.Join(bind, "conf")); err != nil {
		t.Fatal("the bind folder was touched")
	}
	if _, err := dc.ImageInspect(ctx, itBusy); err != nil {
		t.Fatal("the image was removed")
	}
	// A repeat (the result was lost): everything is already gone.
	again := rmOp()
	ok(t, again)
	for _, o := range again.GetStackRemove().GetObjects() {
		if o.GetState() != agentv1.RemovedState_REMOVED_STATE_ALREADY_GONE {
			t.Errorf("repeat: %v", o)
		}
	}

	// Rollback path: stop with RELOCATE and policy "no", then start HELD with the policies back.
	keep := env.name("keep")
	env.service(keep+"-app-1", &container.Config{Image: itBusy, Cmd: []string{"httpd", "-f", "-p", "80"}, Labels: composeLabels(keep, "app")},
		&container.HostConfig{NetworkMode: "none", RestartPolicy: container.RestartPolicy{Name: container.RestartPolicyOnFailure, MaximumRetryCount: 3}}, nil)
	stop = env.do(&agentv1.Operation{Type: restore.TypeStackStop, TypedParams: &agentv1.Operation_StackStop{StackStop: &agentv1.StackStopParams{
		StackKey: "compose:" + keep, Purpose: agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RELOCATE, SetRestartPolicyNo: true}}})
	ok(t, stop)
	k, _ := dc.ContainerInspect(ctx, keep+"-app-1", client.ContainerInspectOptions{})
	if k.Container.State.Running || k.Container.HostConfig.RestartPolicy.Name != container.RestartPolicyDisabled {
		t.Fatal("not held with policy no")
	}
	start := env.do(&agentv1.Operation{Type: restore.TypeStackStart, TypedParams: &agentv1.Operation_StackStart{StackStart: &agentv1.StackStartParams{
		StackKey: "compose:" + keep, Mode: agentv1.StackStartMode_STACK_START_MODE_HELD, HoldOperationId: stop.GetOperationId(),
		RestoreRestartPolicy: true, HealthTimeoutS: 60}}})
	ok(t, start)
	k, _ = dc.ContainerInspect(ctx, keep+"-app-1", client.ContainerInspectOptions{})
	if !k.Container.State.Running || k.Container.HostConfig.RestartPolicy.Name != container.RestartPolicyOnFailure ||
		k.Container.HostConfig.RestartPolicy.MaximumRetryCount != 3 {
		t.Fatalf("after the start: running %t policy %v", k.Container.State.Running, k.Container.HostConfig.RestartPolicy)
	}

	// Portainer deletes a stack with its containers before stack.remove: a volume without the
	// project's label (external: true) is still known as the stack's, one it never mounted is not.
	ext, other := env.name("ext"), env.name("other")
	for _, v := range []string{ext, other} {
		if _, err := dc.VolumeCreate(ctx, client.VolumeCreateOptions{Name: v}); err != nil {
			t.Fatal(err)
		}
	}
	gone := env.name("gone")
	env.service(gone+"-app-1", &container.Config{Image: itBusy, Cmd: []string{"httpd", "-f", "-p", "80"}, Labels: composeLabels(gone, "app")},
		&container.HostConfig{NetworkMode: "none", Mounts: []mount.Mount{{Type: mount.TypeVolume, Source: ext, Target: "/data"}}}, nil)
	stop = env.do(&agentv1.Operation{Type: restore.TypeStackStop, TypedParams: &agentv1.Operation_StackStop{StackStop: &agentv1.StackStopParams{
		StackKey: "compose:" + gone, Purpose: agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RELOCATE, SetRestartPolicyNo: true}}})
	ok(t, stop)
	if _, err := dc.ContainerRemove(ctx, gone+"-app-1", client.ContainerRemoveOptions{}); err != nil {
		t.Fatal(err)
	}
	rm = env.do(&agentv1.Operation{Type: TypeStackRemove, TypedParams: &agentv1.Operation_StackRemove{StackRemove: &agentv1.StackRemoveParams{
		StackKey: "compose:" + gone, HoldOperationId: stop.GetOperationId(), Volumes: []string{ext, other}, RemoveProjectNetworks: true}}})
	ok(t, rm)
	wantObjects(t, rm, map[string]string{"container:" + gone + "-app-1": "ALREADY_GONE/", "volume:" + ext: "REMOVED/", "volume:" + other: "KEPT/outside_stack"})
}
