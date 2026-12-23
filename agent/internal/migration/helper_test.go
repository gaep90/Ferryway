package migration

import (
	"bufio"
	"bytes"
	"context"
	"io"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"ferryway/agent/internal/restore"
)

// A volume of a running stack changes under the walk: what vanishes between the listing of its
// folder and its lstat (a temporary file, a WAL segment, a whole folder) is skipped, and the
// rest is still measured.
func TestMeasureWhileFilesVanish(t *testing.T) {
	root := t.TempDir()
	for name, size := range map[string]int{"a": 10, "b.tmp": 1000, "d/x": 1000, "z": 7} {
		p := filepath.Join(root, name)
		if err := os.MkdirAll(filepath.Dir(p), 0o755); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(p, make([]byte, size), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	defer func() { walkDir = filepath.WalkDir }()
	walkDir = func(p string, fn fs.WalkDirFunc) error {
		return filepath.WalkDir(p, func(path string, d fs.DirEntry, err error) error {
			r := fn(path, d, err)
			if filepath.Base(path) == "a" { // root is listed by now: b.tmp and d are gone before their turn
				_ = os.Remove(filepath.Join(root, "b.tmp"))
				_ = os.RemoveAll(filepath.Join(root, "d"))
			}
			return r
		})
	}
	if got := measure(root); !got.Measured || got.Bytes != 17 {
		t.Fatalf("got %+v", got)
	}
	// Any other error, and a root that is not there, leave the item unmeasured.
	walkDir = func(p string, fn fs.WalkDirFunc) error {
		return filepath.WalkDir(p, func(path string, d fs.DirEntry, err error) error {
			if filepath.Base(path) == "z" {
				err = fs.ErrPermission
			}
			return fn(path, d, err)
		})
	}
	if got := measure(root); got.Measured || got.Bytes != 0 {
		t.Fatalf("unreadable: %+v", got)
	}
	walkDir = func(p string, fn fs.WalkDirFunc) error {
		_ = os.RemoveAll(root)
		return filepath.WalkDir(p, fn)
	}
	if got := measure(root); got.Measured {
		t.Fatalf("root gone: %+v", got)
	}
}

// exportWith runs the helper's export with a shell script as restic and the given stdin.
func exportWith(t *testing.T, script string, stdin io.Reader) *HelperResult {
	t.Helper()
	bin := filepath.Join(t.TempDir(), "restic")
	if err := os.WriteFile(bin, []byte("#!/bin/sh\nwhile [ \"$1\" != -- ]; do shift; done; shift\n"+script), 0o755); err != nil {
		t.Fatal(err)
	}
	h := &helper{in: bufio.NewReader(stdin), restic: bin, tmp: t.TempDir(), req: &Request{Action: ActionExport, Host: "node-example",
		Filename: "/images/" + strings.Repeat("a", 64) + ".tar", Repo: &restore.HelperRepo{URL: "rest:https://central.example.test:8443/repo/a/b/", Password: "test-only-pw"}}}
	return h.do(context.Background())
}

func framed(t *testing.T, data string, ok bool) *bytes.Buffer {
	t.Helper()
	var b bytes.Buffer
	fw := newFrameWriter(&b)
	if _, err := fw.Write([]byte(data)); err != nil {
		t.Fatal(err)
	}
	if _, err := fw.Close(ok); err != nil {
		t.Fatal(err)
	}
	return &b
}

// An export that failed says which side did: restic (the repository, the space for its packs)
// or the Engine's stream.
func TestExportFailureNamesItsCause(t *testing.T) {
	const relayed = `"$@" > /dev/null || { echo '{"message_type":"exit_error","code":1,"message":"Fatal: command failed"}' >&2; exit 1; }
echo '{"message_type":"summary","snapshot_id":"5555","data_added":3}'
`
	if r := exportWith(t, relayed, framed(t, "image", true)); r.Error != "" || r.Snapshot != "5555" {
		t.Fatalf("complete: %+v", r)
	}
	if r := exportWith(t, relayed, framed(t, "image", false)); r.Error != HErrStream {
		t.Fatalf("failed stream: %+v", r)
	}
	cut := framed(t, "image", true)
	cut.Truncate(6)
	if r := exportWith(t, relayed, cut); r.Error != HErrStream {
		t.Fatalf("cut stream: %+v", r)
	}
	// restic gives up in the middle of a good stream.
	const full = `"$@" | head -c 1 > /dev/null
echo '{"message_type":"exit_error","code":1,"message":"Fatal: unable to save snapshot: write /tmp/restic-temp-pack-1: no space left on device"}' >&2
exit 1
`
	r := exportWith(t, full, framed(t, strings.Repeat("image", 1<<20), true))
	if r.Error != HErrRestic || len(r.ResticErrors) != 1 || !strings.Contains(r.ResticErrors[0], "no space left") {
		t.Fatalf("restic out of space: %+v", r)
	}
}
