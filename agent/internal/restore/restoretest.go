package restore

import (
	"context"
	"encoding/json"
	"fmt"
	"io/fs"
	"path"
	"path/filepath"
	"strings"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/client"
	"golang.org/x/sys/unix"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// Temporary volumes of a restore test (docs/dev/phase3-restore-test-design.md): only a volume
// with both the reserved prefix and the label is ever removed.
const (
	testVolumePrefix = "ferryway-test-"
	LabelTest        = "io.ferryway.restore-test" // the operation id
	minFreeAfter     = 1 << 30                    // stays free on the disk, or 10% when more
)

func validateTest(op *agentv1.Operation) error {
	p := op.GetRestoreTest()
	if p == nil {
		return invalid("%s parameters missing", TypeTest)
	}
	if err := validRepository(p.GetRepository()); err != nil {
		return err
	}
	if !snapshotPattern.MatchString(p.GetSnapshotId()) {
		return invalid("invalid snapshot id")
	}
	if !objectNamePattern.MatchString(op.GetOperationId()) {
		return invalid("invalid operation id") // part of a volume name
	}
	if len(p.GetItems()) == 0 || len(p.GetItems()) > maxItems {
		return invalid("items missing")
	}
	for _, it := range p.GetItems() {
		s := it.GetSource()
		switch it.GetKind() {
		case agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME:
			if !objectNamePattern.MatchString(s) {
				return invalid("invalid volume name")
			}
		case agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND_TO_VOLUME:
			if !isAbsClean(s) || s == "/" || strings.ContainsAny(s, ":,\x00") {
				return invalid("invalid bind path")
			}
		default: // never a host folder
			return invalid("invalid item kind")
		}
	}
	return nil
}

func testTimeout(op *agentv1.Operation) time.Duration {
	return bounded(op.GetRestoreTest().GetTimeoutS(), maxDataTimeout, maxDataTimeout)
}

// runTest restores the items one at a time, each into its own temporary volume removed before
// the next: the space needed is that of the largest item.
func runTest(ctx context.Context, e *Executor, r *run, op *agentv1.Operation) (*agentv1.OperationResult, error) {
	p := op.GetRestoreTest()
	res := &agentv1.RestoreTestResult{}
	out := &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_RestoreTest{RestoreTest: res}}
	r.progress("check", -1)
	// One long operation at a time: any test volume found now is a leftover.
	e.sweepTestVolumes(ctx)
	scan, err := e.Scanner.Scan(ctx)
	if err != nil {
		return out, err
	}
	if scan.Own == nil {
		return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_OWN_CONTAINER, "")
	}
	repo, err := e.helperRepo(p.GetRepository())
	if err != nil {
		return out, err
	}
	for _, it := range p.GetItems() {
		res.Items = append(res.Items, &agentv1.RestoreTestItemResult{Kind: it.GetKind(), Source: it.GetSource()})
	}
	n := len(p.GetItems())
	for i, it := range p.GetItems() {
		source, step := snapVolumes+it.GetSource(), "test volume "+it.GetSource()
		if it.GetKind() == agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND_TO_VOLUME {
			source, step = snapBinds+it.GetSource(), "test bind "+it.GetSource()
		}
		r.progress(step, int32(i*100/n))
		name := fmt.Sprintf("%s%s-%d", testVolumePrefix, r.id, i)
		hr, err := func() (*HelperResult, error) {
			// Before the create: a create cut by a cancel may still have made the volume.
			defer func() {
				if !e.removeTestVolume(ctx, name) {
					res.LeftoverVolumes = append(res.LeftoverVolumes, name)
				}
			}()
			if _, err := e.API.VolumeCreate(ctx, client.VolumeCreateOptions{Name: name, Labels: map[string]string{LabelTest: r.id}}); err != nil {
				if ctx.Err() != nil {
					return nil, ctx.Err()
				}
				return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_DOCKER, "volume_create")
			}
			last := time.Time{}
			return e.runHelper(ctx, scan.Own, &svcSpec{
				opID: r.id, network: true, caps: restoreCaps,
				mounts: []mount.Mount{{Type: mount.TypeVolume, Source: name, Target: targetMount}},
				req: &HelperRequest{Action: ActionTest, Repo: repo, Snapshot: p.GetSnapshotId(), Source: source,
					Target: targetMount, Bytes: it.GetExpectedBytes()},
				onLine: func(line []byte) {
					var st struct {
						MessageType string  `json:"message_type"`
						PercentDone float64 `json:"percent_done"`
					}
					if json.Unmarshal(line, &st) != nil || st.MessageType != "status" || time.Since(last) < 2*time.Second {
						return
					}
					last = time.Now()
					r.progress(step, int32((float64(i)+min(max(st.PercentDone, 0), 1))*100/float64(n)))
				},
			})
		}()
		item := res.Items[i]
		if err == nil {
			for _, m := range hr.ResticErrors {
				e.log().Warn("restic error", "operation_id", r.id, "message", bound(m))
			}
			item.ResticExitCode = int32(hr.ExitCode)
			if hr.Error != "" {
				err = helperFailure(hr)
			} else if hr.Counts == nil {
				err = fail(agentv1.RestoreFailure_RESTORE_FAILURE_HELPER, "counts")
			}
		}
		if err != nil {
			if fe, ok := err.(*failErr); ok {
				item.Failure = fe.code
			}
			return out, err
		}
		c := hr.Counts
		item.RegularFiles, item.RegularFileBytes, item.Dirs, item.Symlinks, item.OtherNodes = c.RegularFiles, c.RegularFileBytes, c.Dirs, c.Symlinks, c.OtherNodes
		item.Done, item.Failure = true, agentv1.RestoreFailure_RESTORE_FAILURE_NONE
	}
	r.progress("done", 100)
	return out, nil
}

// removeTestVolume removes one temporary volume, also after a cancel. The Engine may hold it
// for a moment after its container is gone.
func (e *Executor) removeTestVolume(ctx context.Context, name string) bool {
	dctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 30*time.Second)
	defer cancel()
	poll := e.Poll
	if poll <= 0 {
		poll = time.Second
	}
	var err error
	for range 5 {
		if _, err = e.API.VolumeRemove(dctx, name, client.VolumeRemoveOptions{}); err == nil || cerrdefs.IsNotFound(err) {
			return true
		}
		select {
		case <-dctx.Done():
		case <-time.After(poll):
		}
	}
	e.log().Warn("temporary volume not removed: tried again later", "volume", name, "error", firstLine(err.Error()))
	return false
}

// sweepTestVolumes removes the temporary volumes an interrupted test left.
func (e *Executor) sweepTestVolumes(ctx context.Context) {
	list, err := e.API.VolumeList(ctx, client.VolumeListOptions{})
	if err != nil {
		e.log().Warn("temporary volumes not listed", "error", firstLine(err.Error()))
		return
	}
	for _, v := range list.Items {
		if strings.HasPrefix(v.Name, testVolumePrefix) && v.Labels[LabelTest] != "" && e.removeTestVolume(ctx, v.Name) {
			e.log().Warn("leftover temporary volume removed", "volume", v.Name)
		}
	}
}

// ---------------------------------------------------------------- helper side

// TreeCounts are the nodes below a directory, under the rules of the copy's manifest.
type TreeCounts struct {
	RegularFiles     uint64 `json:"regular_files"`
	RegularFileBytes uint64 `json:"regular_file_bytes"`
	Dirs             uint64 `json:"dirs"`
	Symlinks         uint64 `json:"symlinks"`
	OtherNodes       uint64 `json:"other_nodes"`
}

func (h *helperRun) test(ctx context.Context) *HelperResult {
	var st unix.Statfs_t
	if err := unix.Statfs(h.req.Target, &st); err != nil {
		return &HelperResult{Error: HErrUnsupported, What: h.req.Target}
	}
	bs := uint64(st.Bsize)
	if !spaceFits(h.req.Bytes, st.Bavail*bs, st.Blocks*bs) {
		return &HelperResult{Error: HErrNoSpace}
	}
	res := h.restore(ctx)
	if res.Error != "" || res.Counts != nil {
		return res
	}
	counts, err := countTree(ctx, h.req.Target)
	if ctx.Err() != nil {
		return &HelperResult{Error: HErrInterrupted}
	}
	if err != nil {
		return &HelperResult{Error: HErrCount}
	}
	res.Counts = counts
	return res
}

// singleFile are the restore arguments for a source that is a file (a bind of one file): restic
// has no subfolder for it, so its folder is restored with a pattern for that name only.
func singleFile(snapshot, source string) []string {
	name := globEscaper.Replace(path.Base(source))
	return []string{snapshot + ":" + path.Dir(source), "--include", "/" + name}
}

var globEscaper = strings.NewReplacer(`\`, `\\`, "*", `\*`, "?", `\?`, "[", `\[`, "]", `\]`)

// spaceFits: after writing need bytes, 10% of the disk and at least 1 GiB stay free.
func spaceFits(need, avail, total uint64) bool {
	keep := max(total/10, minFreeAfter)
	return avail >= keep && need <= avail-keep
}

func countTree(ctx context.Context, root string) (*TreeCounts, error) {
	c := &TreeCounts{}
	err := filepath.WalkDir(root, func(p string, d fs.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if ctx.Err() != nil {
			return ctx.Err()
		}
		if p == root {
			return nil
		}
		switch t := d.Type(); {
		case t.IsRegular():
			info, err := d.Info()
			if err != nil {
				return err
			}
			c.RegularFiles++
			c.RegularFileBytes += uint64(info.Size())
		case t.IsDir():
			c.Dirs++
		case t&fs.ModeSymlink != 0:
			c.Symlinks++
		default:
			c.OtherNodes++
		}
		return nil
	})
	return c, err
}
