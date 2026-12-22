//go:build integration

// Two engines with different image stores, and a node that restarts. Run by
// "./dev go-it-migration-cross": two privileged Docker-in-Docker engines on one private network,
// 28.0.4 (classic image store) and 29.10.0 (containerd store), and one repository (rclone serve
// restic over TLS with client certificates) both reach by address. This compiled test runs once
// per phase inside the engine the phase is about (FW_IT_PHASE), as the agent of that node, and
// hands facts to the next phase in a JSON file. All values are invented.
//
//	pki                 certificates of the repository server and of the nodes
//	export <n>          image.export of a locally built image
//	import <n>          image.import on the other engine, its refusals, cancels and repeats, then
//	                    the export of that image from there (the way back)
//	back <n>            image.import of it on the first engine
//	hold, cut, restarted  relocate stops, one cut by the death of the agent, then a node restart
package migration

import (
	"context"
	"crypto/ecdsa"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"reflect"
	"slices"
	"strings"
	"testing"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/api/types/network"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/backup"
	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/restore"
	"ferryway/agent/internal/state"
	"ferryway/agent/internal/testpki"
)

// hookAPI is the Docker client with hooks at the worst moments.
type hookAPI struct {
	*client.Client
	onLoad func(io.Reader) io.Reader
	onStop func(id string)
}

func (a *hookAPI) ImageLoad(ctx context.Context, in io.Reader, o ...client.ImageLoadOption) (client.ImageLoadResult, error) {
	if a.onLoad != nil {
		in = a.onLoad(in)
	}
	return a.Client.ImageLoad(ctx, in, o...)
}

func (a *hookAPI) ContainerStop(ctx context.Context, id string, o client.ContainerStopOptions) (client.ContainerStopResult, error) {
	if a.onStop != nil {
		a.onStop(id)
	}
	return a.Client.ContainerStop(ctx, id, o)
}

// readHook calls at once n bytes were read, or at the end of the stream when n is negative.
type readHook struct {
	r    io.Reader
	n    int
	call func()
}

func (h *readHook) Read(p []byte) (int, error) {
	n, err := h.r.Read(p)
	if h.call != nil && (h.n >= 0 && n >= h.n || h.n < 0 && err == io.EOF) {
		h.call()
		h.call = nil
	}
	h.n -= n
	return n, err
}

type crossImage struct {
	Ref, ID  string
	Store    string // the engine's snapshotter driver type ("" on the classic store)
	Layers   []string
	Cmd, Env []string
}

type crossExport struct {
	Snapshot, ImageID, SHA256 string
	Bytes                     uint64
}

func crossEnv(t *testing.T) (*itEnv, *hookAPI, string) {
	work, prefix, url := os.Getenv("FW_IT_WORK"), os.Getenv("FW_IT_PREFIX"), os.Getenv("FW_IT_URL")
	dc, err := client.New(client.FromEnv)
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 14*time.Minute)
	t.Cleanup(cancel)
	env := &itEnv{t: t, ctx: ctx, dc: dc, prefix: prefix, net: prefix + "-net", work: work, pki: filepath.Join(work, "pki"), url: url}
	read := func(name string) []byte {
		b, err := os.ReadFile(filepath.Join(env.pki, name))
		if err != nil {
			t.Fatal(err)
		}
		return b
	}
	cert := func(b []byte) *x509.Certificate {
		blk, _ := pem.Decode(b)
		c, err := x509.ParseCertificate(blk.Bytes)
		if err != nil {
			t.Fatal(err)
		}
		return c
	}
	key, err := state.ParseKey(read("node.key"))
	if err != nil {
		t.Fatal(err)
	}
	ca, node := cert(read("ca.pem")), cert(read("node.pem"))
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	api := &hookAPI{Client: dc}
	scanner := &inventory.Scanner{API: dc, Hostname: os.Hostname}
	log := slog.New(slog.NewTextHandler(os.Stderr, nil))
	j, err := backup.OpenJournal(filepath.Join(work, "state", "journal"), nil)
	if err != nil {
		t.Fatal(err)
	}
	env.r = &restore.Executor{API: api, Scanner: scanner, Log: log, StateDir: filepath.Join(work, "state"), Journal: j,
		Identity: func() (*state.Identity, error) {
			return &state.Identity{NodeID: "node-example", Key: key, Cert: node, CertPEM: testpki.CertPEM(node), CA: ca}, nil
		},
		Poll: 200 * time.Millisecond, Stability: time.Second}
	env.o = &Ops{R: env.r, API: api, Scanner: scanner, Log: log, NodeID: func() string { return "node-example" },
		HelperImage:  itRestic,
		HelperCmd:    []string{exe, HelperCommand, "-restic", "/usr/bin/restic"},
		HelperMounts: []mount.Mount{{Type: mount.TypeBind, Source: filepath.Dir(exe), Target: filepath.Dir(exe), ReadOnly: true}},
		NamePrefix:   env.name("svc-")}
	env.o.Register()
	info, err := dc.Info(ctx, client.InfoOptions{})
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("engine %s, image store %s %v", info.Info.ServerVersion, info.Info.Driver, info.Info.DriverStatus[:min(1, len(info.Info.DriverStatus))])
	return env, api, platformOf(info)
}

func (env *itEnv) image(ref string) crossImage {
	env.t.Helper()
	im, err := env.dc.ImageInspect(env.ctx, ref)
	if err != nil {
		env.t.Fatal(err)
	}
	info, err := env.dc.Info(env.ctx, client.InfoOptions{})
	if err != nil {
		env.t.Fatal(err)
	}
	store := ""
	for _, kv := range info.Info.DriverStatus {
		if kv[0] == "driver-type" {
			store = kv[1]
		}
	}
	return crossImage{Ref: ref, Store: store, ID: im.ID, Layers: im.RootFS.Layers, Cmd: im.Config.Cmd, Env: im.Config.Env}
}

func (env *itEnv) export(ref, platform string) crossExport {
	env.t.Helper()
	project := env.name("cross-" + randHex())
	id := env.service(project+"-app-1", &container.Config{Image: ref, Labels: composeLabels(project, "app")},
		&container.HostConfig{NetworkMode: "none"}, nil)
	defer env.dc.ContainerRemove(context.Background(), id, client.ContainerRemoveOptions{Force: true})
	res := env.do(&agentv1.Operation{Type: TypeImageExport, TypedParams: &agentv1.Operation_ImageExport{ImageExport: &agentv1.ImageExportParams{
		StackKey: "compose:" + project, StackId: itStack, Repository: env.repo(), References: []string{ref}, Platform: platform}}})
	ok(env.t, res)
	ex := res.GetImageExport().GetImages()[0]
	return crossExport{Snapshot: ex.GetSnapshotId(), ImageID: ex.GetImageId(), SHA256: ex.GetSha256(), Bytes: ex.GetTarBytes()}
}

func importOp(env *itEnv, ref, platform string, ex crossExport) *agentv1.Operation {
	return &agentv1.Operation{Type: TypeImageImport, TypedParams: &agentv1.Operation_ImageImport{ImageImport: &agentv1.ImageImportParams{
		Repository: env.repo(), Platform: platform, Images: []*agentv1.ImageImportItem{{SnapshotId: ex.Snapshot, SourceImageId: ex.ImageID,
			References: []string{ref}, TarBytes: ex.Bytes, Sha256: ex.SHA256}}}}}
}

func (env *itEnv) runs(ref string) {
	env.t.Helper()
	if out, _ := env.run(ref, []string{"cat", "/etc/example-app"}, &container.HostConfig{NetworkMode: "none"}, false); strings.TrimSpace(out) != "node-example" {
		env.t.Fatalf("%s: content %q", ref, out)
	}
}

func (env *itEnv) absent(ref string) bool {
	_, err := env.dc.ImageInspect(env.ctx, ref)
	if err != nil && !cerrdefs.IsNotFound(err) {
		env.t.Fatal(err)
	}
	return err != nil
}

func save(t *testing.T, name string, v any) {
	t.Helper()
	b, err := json.Marshal(v)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(name, b, 0o644); err != nil {
		t.Fatal(err)
	}
}

func load(t *testing.T, name string, v any) {
	t.Helper()
	b, err := os.ReadFile(name)
	if err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal(b, v); err != nil {
		t.Fatal(err)
	}
}

type crossFacts struct {
	Source, Arrival crossImage
	Out, Back       crossExport
}

func TestCross(t *testing.T) {
	phase, arg, _ := strings.Cut(os.Getenv("FW_IT_PHASE"), " ")
	facts := filepath.Join(os.Getenv("FW_IT_WORK"), "facts-"+arg+".json")
	switch phase {
	case "":
		t.Skip("FW_IT_PHASE not set (run ./dev go-it-migration-cross)")
	case "pki":
		crossPKI(t, arg)
	case "export":
		env, _, platform := crossEnv(t)
		ref := env.prefix + "/local-app:" + arg
		f := crossFacts{Source: env.image(ref), Out: env.export(ref, platform)}
		t.Logf("source image %s, tar %d bytes", f.Source.ID, f.Out.Bytes)
		save(t, facts, f)
	case "import":
		crossImport(t, facts)
	case "back":
		crossBack(t, facts)
	case "hold":
		crossHold(t)
	case "cut":
		crossCut(t)
	case "restarted":
		crossRestarted(t)
	default:
		t.Fatalf("phase %q", phase)
	}
}

func crossPKI(t *testing.T, addr string) {
	dir := filepath.Join(os.Getenv("FW_IT_WORK"), "pki")
	if err := os.MkdirAll(dir, 0o755); err != nil {
		t.Fatal(err)
	}
	ca := testpki.NewCA(t)
	server := ca.ServerCert(t, addr)
	serverKey, _ := state.EncodeKey(server.PrivateKey.(*ecdsa.PrivateKey))
	key := testpki.NewKey(t)
	keyPEM, _ := state.EncodeKey(key)
	cert := ca.ClientCert(t, &key.PublicKey, "node-example", time.Now().Add(-time.Hour), time.Now().Add(3*time.Hour))
	writePEM(t, filepath.Join(dir, "ca.pem"), ca.PEM())
	writePEM(t, filepath.Join(dir, "node.pem"), testpki.CertPEM(cert))
	writePEM(t, filepath.Join(dir, "node.key"), keyPEM)
	writePEM(t, filepath.Join(dir, "client.pem"), testpki.CertPEM(cert), keyPEM)
	writePEM(t, filepath.Join(dir, "server.key"), serverKey)
	// Last: the server container waits for it.
	writePEM(t, filepath.Join(dir, "server.pem"), pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate[0]}))
}

func crossImport(t *testing.T, facts string) {
	env, api, platform := crossEnv(t)
	var f crossFacts
	load(t, facts, &f)
	ref := f.Source.Ref
	if !env.absent(ref) {
		t.Fatal("the image is already here")
	}

	// Cancelled while the tar goes in, and right after all of it went in (the load may still
	// finish): no reference is left either way.
	for name, n := range map[string]int{"middle": 1 << 20, "complete": -1} {
		op := importOp(env, ref, platform, f.Out)
		cancelled := false
		api.onLoad = func(r io.Reader) io.Reader {
			return &readHook{r: r, n: n, call: func() { cancelled = true; env.r.Cancel(op.GetOperationId()) }}
		}
		res := env.do(op)
		api.onLoad = nil
		if !cancelled || res.GetOutcome() == agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED {
			t.Fatalf("%s: cancelled %t, %v", name, cancelled, res)
		}
		t.Logf("cancel, %s: %v %v", name, res.GetOutcome(), res.GetImageImport())
		if done := res.GetOutcome() == agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED; done == env.absent(ref) {
			t.Fatalf("%s: outcome %v, image absent %t", name, res.GetOutcome(), env.absent(ref))
		}
		if !env.absent(ref) {
			if _, err := env.dc.ImageRemove(env.ctx, ref, client.ImageRemoveOptions{}); err != nil {
				t.Fatal(err)
			}
		}
	}

	res := env.do(importOp(env, ref, platform, f.Out))
	ok(t, res)
	f.Arrival = env.image(ref)
	t.Logf("source id %s\narrival id %s", f.Source.ID, f.Arrival.ID)
	if got := res.GetImageImport().GetImages()[0]; !got.GetLoaded() || got.GetImageId() != f.Arrival.ID {
		t.Fatalf("import %v", got)
	}
	// The ids differ between the stores; the content does not.
	if f.Arrival.ID == f.Source.ID {
		t.Fatal("same id on both stores: the engines do not have different stores")
	}
	if !slices.Equal(f.Arrival.Layers, f.Source.Layers) || !reflect.DeepEqual(f.Arrival.Cmd, f.Source.Cmd) || !reflect.DeepEqual(f.Arrival.Env, f.Source.Env) {
		t.Fatalf("content differs:\n%+v\n%+v", f.Source, f.Arrival)
	}
	env.runs(ref)

	// A repeat finds its own image by content: no replace_tag, a container that uses it, no load.
	user := env.service(env.name("user"), &container.Config{Image: ref}, &container.HostConfig{NetworkMode: "none"}, nil)
	defer env.dc.ContainerRemove(context.Background(), user, client.ContainerRemoveOptions{Force: true})
	loads := 0
	api.onLoad = func(r io.Reader) io.Reader { loads++; return r }
	ok(t, env.do(importOp(env, ref, platform, f.Out)))
	if loads != 0 {
		t.Fatal("loaded again")
	}
	// Another image under that reference is still refused.
	other := env.prefix + "/other:1"
	if _, err := env.dc.ImageTag(env.ctx, client.ImageTagOptions{Source: ref, Target: other}); err != nil {
		t.Fatal(err)
	}
	if _, err := env.dc.ImageTag(env.ctx, client.ImageTagOptions{Source: itBusy, Target: ref}); err != nil {
		t.Fatal(err)
	}
	if r := env.do(importOp(env, ref, platform, f.Out)); r.GetImageImport().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_TAG_IN_USE {
		t.Fatalf("another image: %v", r)
	}
	if _, err := env.dc.ImageTag(env.ctx, client.ImageTagOptions{Source: other, Target: ref}); err != nil {
		t.Fatal(err)
	}
	api.onLoad = nil

	// The way back: this engine exports the image it got.
	f.Back = env.export(ref, platform)
	save(t, facts, f)
}

func crossBack(t *testing.T, facts string) {
	env, api, platform := crossEnv(t)
	var f crossFacts
	load(t, facts, &f)
	ref := f.Source.Ref
	loads := 0
	api.onLoad = func(r io.Reader) io.Reader { loads++; return r }
	// The first engine still has the image it built. On the classic store its id is the digest of
	// the configuration, which every tar carries: recognised. On the containerd store it is the
	// digest of the manifest, and the classic store in between wrote another manifest (layers
	// uncompressed): taken for another image, never moved without the user's word.
	res := env.do(importOp(env, ref, platform, f.Back))
	if classic := !strings.HasPrefix(env.image(ref).Store, "io.containerd"); classic {
		ok(t, res)
	} else if res.GetImageImport().GetFailure() != agentv1.MigrationFailure_MIGRATION_FAILURE_TAG_EXISTS {
		t.Fatalf("back on the containerd store: %v", res)
	}
	if loads != 0 {
		t.Fatal("loaded over the image this node built")
	}
	if _, err := env.dc.ImageRemove(env.ctx, ref, client.ImageRemoveOptions{Force: true, PruneChildren: true}); err != nil {
		t.Fatal(err)
	}
	ok(t, env.do(importOp(env, ref, platform, f.Back)))
	got := env.image(ref)
	t.Logf("built here %s, back from the other store %s", f.Source.ID, got.ID)
	if loads != 1 || !slices.Equal(got.Layers, f.Source.Layers) {
		t.Fatalf("loads %d, %+v", loads, got)
	}
	env.runs(ref)
}

// ---------------------------------------------------------------- a node restart (open point "remnant")

var crossPolicies = map[string]container.RestartPolicy{
	"always":  {Name: container.RestartPolicyAlways},
	"unless":  {Name: container.RestartPolicyUnlessStopped},
	"failing": {Name: container.RestartPolicyOnFailure},
	"none":    {Name: container.RestartPolicyDisabled},
}

func (env *itEnv) policyStack(project string, mounts ...mount.Mount) {
	for svc, p := range crossPolicies {
		cmd := []string{"sleep", "3600"} // PID 1 ignores SIGTERM: killed, exit code 137
		env.service(project+"-"+svc+"-1", &container.Config{Image: itBusy, Cmd: cmd, Labels: composeLabels(project, svc)},
			&container.HostConfig{NetworkMode: "none", RestartPolicy: p, Mounts: mounts}, nil)
	}
}

func relocateOp(project string) *agentv1.Operation {
	return &agentv1.Operation{Type: restore.TypeStackStop, TypedParams: &agentv1.Operation_StackStop{StackStop: &agentv1.StackStopParams{
		StackKey: "compose:" + project, Purpose: agentv1.StackHoldPurpose_STACK_HOLD_PURPOSE_RELOCATE, SetRestartPolicyNo: true}}}
}

func crossHold(t *testing.T) {
	env, _, _ := crossEnv(t)
	// What stack.remove must leave alone: the volume of another project mounted here, and one of
	// the project's networks that a stopped container of nobody's joins.
	theirs := env.name("theirs")
	if _, err := env.dc.VolumeCreate(env.ctx, client.VolumeCreateOptions{Name: theirs,
		Labels: map[string]string{inventory.LabelProject: env.name("neighbour")}}); err != nil {
		t.Fatal(err)
	}
	for _, n := range []string{"default", "shared"} {
		if _, err := env.dc.NetworkCreate(env.ctx, env.name("held")+"_"+n, client.NetworkCreateOptions{Driver: "bridge",
			Labels: map[string]string{inventory.LabelProject: env.name("held"), inventory.LabelNetwork: n}}); err != nil {
			t.Fatal(err)
		}
	}
	stranger := env.service(env.name("stranger"), &container.Config{Image: itBusy, Cmd: []string{"sleep", "3600"}},
		&container.HostConfig{NetworkMode: container.NetworkMode(env.name("held") + "_shared")}, nil)
	if _, err := env.dc.ContainerKill(env.ctx, stranger, client.ContainerKillOptions{Signal: "SIGKILL"}); err != nil {
		t.Fatal(err)
	}
	env.policyStack(env.name("held"), mount.Mount{Type: mount.TypeVolume, Source: theirs, Target: "/theirs"})
	ok(t, env.do(relocateOp(env.name("held"))))
	// Made after the stop and never started, as a deployment cut in the middle leaves it.
	if _, err := env.dc.ContainerCreate(env.ctx, client.ContainerCreateOptions{Name: env.name("held") + "-late-1",
		Config:           &container.Config{Image: itBusy, Cmd: []string{"sleep", "3600"}, Labels: composeLabels(env.name("held"), "late")},
		HostConfig:       &container.HostConfig{NetworkMode: "none", RestartPolicy: crossPolicies["always"]},
		NetworkingConfig: &network.NetworkingConfig{}}); err != nil {
		t.Fatal(err)
	}
	// A control: a container with policy "always" does come back.
	env.service(env.name("control"), &container.Config{Image: itBusy, Cmd: []string{"sleep", "3600"}},
		&container.HostConfig{NetworkMode: "none", RestartPolicy: crossPolicies["always"]}, nil)
	env.policyStack(env.name("cut"))
}

// crossCut ends this process (the agent) right before its second container stop, as a SIGKILL
// would: nothing after this point runs. (PID 1 of a container cannot send itself a SIGKILL.)
func crossCut(t *testing.T) {
	env, api, _ := crossEnv(t)
	n := 0
	api.onStop = func(string) {
		if n++; n == 2 {
			os.Exit(137)
		}
	}
	env.do(relocateOp(env.name("cut")))
	t.Fatal("not killed")
}

func crossRestarted(t *testing.T) {
	env, _, _ := crossEnv(t)
	up := func(name string) bool {
		c, err := env.dc.ContainerInspect(env.ctx, name, client.ContainerInspectOptions{})
		if err != nil {
			t.Fatal(err)
		}
		return c.Container.State.Running || c.Container.State.Restarting
	}
	for i := 0; !up(env.name("control")); i++ {
		if i == 60 {
			t.Fatal("the control container did not come back: the restart proves nothing")
		}
		time.Sleep(500 * time.Millisecond)
	}
	if _, err := env.r.RecoverAll(env.ctx); err != nil {
		t.Fatal(err)
	}
	time.Sleep(5 * time.Second) // Docker's restart delay is at most one minute, 100 ms at first
	for _, project := range []string{env.name("held"), env.name("cut")} {
		for svc := range crossPolicies {
			name := project + "-" + svc + "-1"
			c, err := env.dc.ContainerInspect(env.ctx, name, client.ContainerInspectOptions{})
			if err != nil {
				t.Fatal(err)
			}
			if up(name) || c.Container.HostConfig.RestartPolicy.Name != container.RestartPolicyDisabled {
				t.Errorf("%s: state %s, policy %q", name, c.Container.State.Status, c.Container.HostConfig.RestartPolicy.Name)
			}
		}
		if !env.r.Held("compose:" + project) {
			t.Errorf("%s: not held", project)
		}
	}
	if up(env.name("held") + "-late-1") {
		t.Error("the container made after the stop and never started came up")
	}
	// The cut stop is reported as held; its hold starts the stack again only when asked.
	var cut *agentv1.OperationResult
	for _, je := range env.r.ResyncEntries(nil) {
		if je.GetStackHold().GetStackKey() == "compose:"+env.name("cut") {
			cut = je.GetRestoreResult()
		}
	}
	if !cut.GetStackStop().GetHeld() || len(cut.GetStackStop().GetStopped()) != len(crossPolicies) {
		t.Fatalf("cut stop reported as %v", cut)
	}
	start := env.do(&agentv1.Operation{Type: restore.TypeStackStart, TypedParams: &agentv1.Operation_StackStart{StackStart: &agentv1.StackStartParams{
		StackKey: "compose:" + env.name("cut"), Mode: agentv1.StackStartMode_STACK_START_MODE_HELD, HoldOperationId: cut.GetOperationId(),
		RestoreRestartPolicy: true, HealthTimeoutS: 60}}})
	ok(t, start)
	for svc, p := range crossPolicies {
		c, err := env.dc.ContainerInspect(env.ctx, env.name("cut")+"-"+svc+"-1", client.ContainerInspectOptions{})
		if err != nil {
			t.Fatal(err)
		}
		if !c.Container.State.Running || c.Container.HostConfig.RestartPolicy.Name != p.Name {
			t.Errorf("%s after the start: %s, policy %q", svc, c.Container.State.Status, c.Container.HostConfig.RestartPolicy.Name)
		}
	}
	crossRemove(t, env)
}

// crossRemove removes the held stack after the restart (the arrival stack of a rollback).
func crossRemove(t *testing.T, env *itEnv) {
	project, shared := env.name("held"), env.name("held")+"_shared"
	n, err := env.dc.NetworkInspect(env.ctx, shared, client.NetworkInspectOptions{})
	if err != nil {
		t.Fatal(err)
	}
	if len(n.Network.Containers) != 0 {
		t.Fatal("the Engine lists a stopped container in its network: the agent's own check is not needed")
	}
	hold := ""
	for _, je := range env.r.ResyncEntries(nil) {
		if h := je.GetStackHold(); h.GetStackKey() == "compose:"+project && h.GetState() == "held" {
			hold = h.GetHoldOperationId()
		}
	}
	res := env.do(&agentv1.Operation{Type: TypeStackRemove, TypedParams: &agentv1.Operation_StackRemove{StackRemove: &agentv1.StackRemoveParams{
		StackKey: "compose:" + project, HoldOperationId: hold, Volumes: []string{env.name("theirs")}, RemoveProjectNetworks: true}}})
	ok(t, res)
	want := map[string]string{"volume:" + env.name("theirs"): "KEPT/outside_stack", "network:" + shared: "KEPT/attached",
		"network:" + project + "_default": "REMOVED/", "container:" + project + "-late-1": "KEPT/not_held"}
	for svc := range crossPolicies {
		want["container:"+project+"-"+svc+"-1"] = "REMOVED/"
	}
	wantObjects(t, res, want)
	if !res.GetStackRemove().GetHoldReleased() {
		t.Error("hold not released")
	}
	// The stranger still starts: its network is there.
	if _, err := env.dc.ContainerStart(env.ctx, env.name("stranger"), client.ContainerStartOptions{}); err != nil {
		t.Errorf("the other container no longer starts: %v", err)
	}

	// Leftovers: only the network this agent made.
	made := env.do(&agentv1.Operation{Type: restore.TypeNetworkCreate, TypedParams: &agentv1.Operation_RestoreNetworkCreate{
		RestoreNetworkCreate: &agentv1.RestoreNetworkCreateParams{Name: env.name("made")}}})
	ok(t, made)
	if _, err := env.dc.NetworkCreate(env.ctx, env.name("byhand"), client.NetworkCreateOptions{Driver: "bridge"}); err != nil {
		t.Fatal(err)
	}
	res = env.do(&agentv1.Operation{Type: TypeStackRemove, TypedParams: &agentv1.Operation_StackRemove{StackRemove: &agentv1.StackRemoveParams{
		Networks: []string{env.name("made"), env.name("byhand")}, MigrationId: "0193b8a0-0000-7000-8000-00000000000d"}}})
	ok(t, res)
	wantObjects(t, res, map[string]string{"network:" + env.name("made"): "REMOVED/", "network:" + env.name("byhand"): "KEPT/outside_stack"})
}
