//go:build integration

package restore

import (
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/client"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// TestIntegrationTest runs restore.test with real Docker, restic and rclone: a good copy, a copy
// that does not fit, and a repository damaged on purpose. No temporary volume may stay.
func TestIntegrationTest(t *testing.T) {
	env := setupIT(t)
	src := env.name("src")
	if _, err := env.dc.VolumeCreate(env.ctx, client.VolumeCreateOptions{Name: src}); err != nil {
		t.Fatal(err)
	}
	env.run(itAlpine, nil, []string{"sh", "-c", `mkdir -p /v/sub/deep && echo one > /v/a && ln /v/a /v/sub/hard && ln -s a /v/link
head -c 300000 /dev/urandom > /v/sub/deep/big && chown -R 999:999 /v && chmod 400 /v/sub/deep/big && mkfifo /v/pipe`},
		&container.HostConfig{Binds: []string{src + ":/v"}, NetworkMode: "none"}, false)
	before := env.manifest(src)
	folder, file := "/srv/example/files", "/srv/example/we*ird [1].conf"
	conf := filepath.Join(env.work, "app.conf") // a bind of one file: restic has no subfolder for it
	if err := os.WriteFile(conf, []byte("example\n"), 0o644); err != nil {
		t.Fatal(err)
	}
	env.restic([]string{src + ":/data/volumes/" + src + ":ro", src + ":/data/binds" + folder + ":ro", conf + ":/data/binds" + file + ":ro"},
		"backup", "--host", "node-example", "--tag", "fw-kind=data", "/data")
	id := snapshotID(t, env.restic(nil, "snapshots", "--json", "--tag", "fw-kind=data"))
	mk := func(bytes uint64) *agentv1.Operation {
		return &agentv1.Operation{Type: TypeTest, TypedParams: &agentv1.Operation_RestoreTest{RestoreTest: &agentv1.RestoreTestParams{
			Repository: repoParams(env), SnapshotId: id, Items: []*agentv1.RestoreTestItem{
				{Kind: agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, Source: src, ExpectedBytes: bytes},
				{Kind: agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND_TO_VOLUME, Source: folder, ExpectedBytes: bytes},
				{Kind: agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND_TO_VOLUME, Source: file, ExpectedBytes: 8},
			}}}}
	}
	clean := func(t *testing.T) {
		t.Helper()
		vols, err := env.dc.VolumeList(env.ctx, client.VolumeListOptions{})
		if err != nil {
			t.Fatal(err)
		}
		for _, v := range vols.Items {
			if strings.HasPrefix(v.Name, testVolumePrefix) {
				t.Errorf("temporary volume left: %s", v.Name)
			}
		}
	}

	t.Run("good copy", func(t *testing.T) {
		r := env.op(mk(300008))
		if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || len(r.GetRestoreTest().GetItems()) != 3 {
			t.Fatalf("got %v", r)
		}
		items := r.GetRestoreTest().GetItems()
		if it := items[2]; !it.GetDone() || it.GetRegularFiles() != 1 || it.GetRegularFileBytes() != 8 || it.GetDirs() != 0 {
			t.Errorf("single file: %v", it)
		}
		for _, it := range items[:2] {
			if !it.GetDone() || it.GetRegularFiles() != 3 || it.GetRegularFileBytes() != 300008 || it.GetDirs() != 2 ||
				it.GetSymlinks() != 1 || it.GetOtherNodes() != 1 {
				t.Errorf("item %v", it)
			}
		}
		clean(t)
		if env.manifest(src) != before {
			t.Error("the stack's volume changed")
		}
	})
	t.Run("no space", func(t *testing.T) {
		r := env.op(mk(1 << 60))
		if r.GetRestoreTest().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_NO_SPACE {
			t.Fatalf("got %v", r)
		}
		clean(t)
	})
	t.Run("damaged repository", func(t *testing.T) {
		out, _ := env.run(itAlpine, nil, []string{"sh", "-c", `n=0; for f in $(find /r -path '*/data/*' -type f -size +100k); do
chmod u+w "$f"; dd if=/dev/zero of="$f" bs=1 seek=50000 count=64 conv=notrunc 2>/dev/null; n=$((n+1)); done; echo $n`},
			&container.HostConfig{Binds: []string{env.name("repo") + ":/r"}, NetworkMode: "none"}, false)
		if strings.TrimSpace(out) == "0" {
			t.Fatal("no pack file damaged")
		}
		r := env.op(mk(300008))
		if r.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED ||
			r.GetRestoreTest().GetFailure() != agentv1.RestoreFailure_RESTORE_FAILURE_RESTIC {
			t.Fatalf("got %v", r)
		}
		clean(t)
	})
}
