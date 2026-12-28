package restore

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"

	"ferryway/agent/internal/dockerfake"
	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

const testOpID = "0193b8a0-0000-7000-8000-0000000000aa"

func testOp(items ...*agentv1.RestoreTestItem) *agentv1.Operation {
	if items == nil {
		items = []*agentv1.RestoreTestItem{
			{Kind: agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, Source: "wa10_data", ExpectedBytes: 300014},
			{Kind: agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND_TO_VOLUME, Source: "/srv/wa10/files", ExpectedBytes: 10},
		}
	}
	return &agentv1.Operation{OperationId: testOpID, Type: TypeTest, TypedParams: &agentv1.Operation_RestoreTest{
		RestoreTest: &agentv1.RestoreTestParams{Repository: repo(), SnapshotId: snap, Items: items}}}
}

// Every item goes into its own labelled volume, removed before the next one is created.
func TestRestoreTestOneVolumeAtATime(t *testing.T) {
	h := newHarness(t)
	var alive []int
	h.answer = func(s *svcSpec) (*HelperResult, error) {
		h.f.mu.Lock()
		alive = append(alive, len(h.f.volumes)-len(h.f.volGone))
		h.f.mu.Unlock()
		return defaultAnswer(s)
	}
	res, rej := h.do(testOp())
	if rej != nil || res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED {
		t.Fatalf("result %v, rejected %v", res, rej)
	}
	if !slices.Equal(alive, []int{1, 1}) || len(h.f.volumes) != 2 || len(h.f.volGone) != 2 {
		t.Fatalf("alive %v, created %d, removed %v", alive, len(h.f.volumes), h.f.volGone)
	}
	for _, v := range h.f.volumes {
		if !strings.HasPrefix(v.Name, testVolumePrefix+testOpID) || v.Labels[LabelTest] != testOpID {
			t.Fatalf("volume %q labels %v", v.Name, v.Labels)
		}
	}
	items := res.GetRestoreTest().GetItems()
	if len(items) != 2 || !items[0].GetDone() || items[0].GetRegularFiles() != 12 || items[0].GetRegularFileBytes() != 300014 ||
		items[0].GetDirs() != 2 || items[0].GetSymlinks() != 1 {
		t.Fatalf("items %v", items)
	}
	first := h.reqs[0]
	if first.req.Action != ActionTest || first.req.Source != "/data/volumes/wa10_data" || first.req.Bytes != 300014 ||
		len(first.binds) != 0 || len(first.mounts) != 1 || !first.network {
		t.Fatalf("spec %+v", first)
	}
	if h.reqs[1].req.Source != "/data/binds/srv/wa10/files" {
		t.Fatalf("bind source %q", h.reqs[1].req.Source)
	}
}

func TestRestoreTestFailureRemovesTheVolumeAndStops(t *testing.T) {
	for code, want := range map[string]agentv1.RestoreFailure{
		HErrRestic:  agentv1.RestoreFailure_RESTORE_FAILURE_RESTIC,
		HErrNoSpace: agentv1.RestoreFailure_RESTORE_FAILURE_NO_SPACE,
	} {
		h := newHarness(t)
		h.answer = func(*svcSpec) (*HelperResult, error) { return &HelperResult{Error: code, ExitCode: 1}, nil }
		res, _ := h.do(testOp())
		got := res.GetRestoreTest()
		if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED || got.GetFailure() != want ||
			got.GetItems()[0].GetFailure() != want || got.GetItems()[0].GetDone() {
			t.Fatalf("%s: %v", code, res)
		}
		if len(h.reqs) != 1 || len(h.f.volGone) != 1 {
			t.Fatalf("%s: %d runs, removed %v", code, len(h.reqs), h.f.volGone)
		}
	}
}

func TestRestoreTestCancelRemovesTheVolume(t *testing.T) {
	h := newHarness(t)
	h.e.helper = func(ctx context.Context, _ *inventory.Container, _ *svcSpec) (*HelperResult, error) {
		h.e.Cancel(testOpID)
		<-ctx.Done()
		return nil, ctx.Err()
	}
	res, _ := h.do(testOp())
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_CANCELLED || len(h.f.volGone) != 1 {
		t.Fatalf("%v, removed %v", res, h.f.volGone)
	}
}

func TestRestoreTestReportsAVolumeItCouldNotRemove(t *testing.T) {
	h := newHarness(t)
	h.f.volErr = map[string]error{testVolumePrefix: errors.New("volume is in use")}
	res, _ := h.do(testOp())
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || len(res.GetRestoreTest().GetLeftoverVolumes()) != 2 {
		t.Fatalf("%v", res)
	}
}

// Prefix and label are both needed: a volume of the user is never removed.
func TestRecoverRemovesOnlyTestVolumes(t *testing.T) {
	h := newHarness(t)
	label := map[string]string{LabelTest: testOpID}
	h.f.AddVolume(dockerfake.Volume(testVolumePrefix+testOpID+"-0", "local", nil, label))
	h.f.AddVolume(dockerfake.Volume(testVolumePrefix+"mine", "local", nil, nil))
	h.f.AddVolume(dockerfake.Volume("wa10_data", "local", nil, label))
	if _, err := h.e.Recover(context.Background()); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(h.f.volGone, []string{testVolumePrefix + testOpID + "-0"}) {
		t.Fatalf("removed %v", h.f.volGone)
	}
}

func TestRestoreTestValidation(t *testing.T) {
	item := func(k agentv1.RestoreItemKind, s string) *agentv1.RestoreTestItem {
		return &agentv1.RestoreTestItem{Kind: k, Source: s}
	}
	vol, bind, direct := agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND_TO_VOLUME, agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND
	for name, op := range map[string]*agentv1.Operation{
		"no items":        testOp([]*agentv1.RestoreTestItem{}...),
		"volume with /":   testOp(item(vol, "a/b")),
		"relative folder": testOp(item(bind, "srv/x")),
		"root folder":     testOp(item(bind, "/")),
		"onto the host":   testOp(item(direct, "/srv/x")),
	} {
		if name == "no items" {
			op.GetRestoreTest().Items = nil
		}
		h := newHarness(t)
		if _, rej := h.do(op); rej.GetReason() != agentv1.RejectReason_REJECT_REASON_INVALID {
			t.Errorf("%s: not refused", name)
		}
	}
}

func TestReservedPrefixRefusedElsewhere(t *testing.T) {
	name := testVolumePrefix + "x"
	h := newHarness(t)
	if _, rej := h.do(&agentv1.Operation{Type: TypeVolumeCreate, TypedParams: &agentv1.Operation_RestoreVolumeCreate{
		RestoreVolumeCreate: &agentv1.RestoreVolumeCreateParams{Name: name}}}); rej == nil {
		t.Error("restore.volume.create took the reserved prefix")
	}
	if _, rej := h.do(&agentv1.Operation{Type: TypeData, TypedParams: &agentv1.Operation_RestoreData{RestoreData: &agentv1.RestoreDataParams{
		Repository: repo(), SnapshotId: snap, Items: []*agentv1.RestoreDataItem{
			{Kind: agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, Source: "wa10_data", Target: name}}}}}); rej == nil {
		t.Error("restore.data took the reserved prefix")
	}
}

func TestCountTree(t *testing.T) {
	d := t.TempDir()
	must := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	must(os.Mkdir(filepath.Join(d, "sub"), 0o700))
	must(os.WriteFile(filepath.Join(d, "a"), []byte("12345"), 0o600))
	must(os.Link(filepath.Join(d, "a"), filepath.Join(d, "sub", "b")))
	must(os.Symlink("a", filepath.Join(d, "l")))
	must(os.Symlink("/", filepath.Join(d, "sub", "root"))) // never followed
	got, err := countTree(context.Background(), d)
	must(err)
	if *got != (TreeCounts{RegularFiles: 2, RegularFileBytes: 10, Dirs: 1, Symlinks: 2}) {
		t.Fatalf("%+v", *got)
	}
}

func TestSpaceFits(t *testing.T) {
	const gib = 1 << 30
	for _, c := range []struct {
		need, avail, total uint64
		want               bool
	}{
		{5 * gib, 20 * gib, 100 * gib, true},
		{11 * gib, 20 * gib, 100 * gib, false}, // 10 GiB stay free
		{gib, 2 * gib, 4 * gib, true},          // at least 1 GiB stays free
		{gib + 1, 2 * gib, 4 * gib, false},
		{^uint64(0), 20 * gib, 100 * gib, false},
		{0, 0, 4 * gib, false},
	} {
		if got := spaceFits(c.need, c.avail, c.total); got != c.want {
			t.Errorf("%+v: %v", c, got)
		}
	}
}

// A bind of a single file: restic restores no subfolder that is a file, so the parent is
// restored with a pattern for that name only. A socket has nothing to restore.
func TestHelperTestOfASingleFile(t *testing.T) {
	node := func(kind string) string {
		return `echo '{"message_type":"node","type":"` + kind + `","path":"/data/binds/srv/a*[1].conf"}'`
	}
	req := &HelperRequest{Action: ActionTest, Repo: testRepo(), Snapshot: snap, Source: "/data/binds/srv/a*[1].conf"}

	dir := t.TempDir()
	req.Target = t.TempDir()
	res, _, _ := runHelperMain(t, fakeBin(t, dir, `case $cmd in ls) `+node("file")+` ;; restore) echo data > "$target/x" ;; esac`), req)
	if res.Error != "" || res.Counts == nil || res.Counts.RegularFiles != 1 {
		t.Fatalf("got %+v", res)
	}
	args, _ := os.ReadFile(filepath.Join(dir, "args"))
	if want := "restore " + snap + `:/data/binds/srv --include /a\*\[1\].conf --target ` + req.Target; !strings.Contains(string(args), want) {
		t.Fatalf("args lack %q:\n%s", want, args)
	}

	dir, req.Target = t.TempDir(), t.TempDir()
	res, _, _ = runHelperMain(t, fakeBin(t, dir, `case $cmd in ls) `+node("socket")+` ;; restore) exit 1 ;; esac`), req)
	if res.Error != "" || res.Counts == nil || *res.Counts != (TreeCounts{OtherNodes: 1}) {
		t.Fatalf("got %+v", res)
	}
}
