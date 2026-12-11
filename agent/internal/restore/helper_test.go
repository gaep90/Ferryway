package restore

import (
	"bufio"
	"bytes"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"
)

// fakeBin writes an executable shell script standing in for restic or Compose. It logs
// its arguments to <dir>/args and the password it received to <dir>/pw.
func fakeBin(t *testing.T, dir, body string) string {
	t.Helper()
	p := filepath.Join(dir, "fake-bin")
	script := "#!/bin/sh\necho \"$*\" >> " + dir + "/args\nprintf '%s' \"$RESTIC_PASSWORD\" > " + dir + "/pw\n" +
		"cmd=''; target=''; prev=''; cert=''\nfor a in \"$@\"; do case \"$a\" in ls|restore|dump|up) [ -z \"$cmd\" ] && cmd=$a;; esac\n" +
		"[ \"$prev\" = --target ] && target=$a; [ \"$prev\" = --tls-client-cert ] && cert=$a; prev=$a; done\n" +
		"[ -n \"$cert\" ] && cp \"$cert\" " + dir + "/cert && stat -c %a \"$cert\" > " + dir + "/certmode\n" + body
	if err := os.WriteFile(p, []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}
	return p
}

func runHelperMain(t *testing.T, bin string, req *HelperRequest) (*HelperResult, []string, int) {
	t.Helper()
	in, err := json.Marshal(req)
	if err != nil {
		t.Fatal(err)
	}
	var out bytes.Buffer
	code := HelperMain([]string{"-restic", bin, "-compose", bin, "-tmp", t.TempDir()}, bytes.NewReader(in), &out)
	var lines []string
	var res *HelperResult
	sc := bufio.NewScanner(&out)
	sc.Buffer(make([]byte, 64<<10), 16<<20)
	for sc.Scan() {
		lines = append(lines, sc.Text())
		var r HelperResult
		if json.Unmarshal(sc.Bytes(), &r) == nil && r.MessageType == MessageResult {
			res = &r
		}
	}
	if res == nil {
		t.Fatalf("no result line: %q", out.String())
	}
	if strings.Contains(out.String(), "test-only-pw") || strings.Contains(out.String(), "PRIVATE KEY") {
		t.Fatal("a secret reached stdout")
	}
	return res, lines, code
}

func testRepo() *HelperRepo {
	return &HelperRepo{URL: "rest:https://central.example.test:8443/repo/a/b/", Password: "test-only-pw",
		ClientPEM: "-----BEGIN CERTIFICATE-----\nAA==\n-----END CERTIFICATE-----\n-----BEGIN EC PRIVATE KEY-----\nAA==\n-----END EC PRIVATE KEY-----\n",
		CAPEM:     "-----BEGIN CERTIFICATE-----\nBB==\n-----END CERTIFICATE-----\n"}
}

func lsNode(path string) string {
	return fmt.Sprintf(`echo '{"message_type":"snapshot","id":"x"}'; echo '{"message_type":"node","type":"dir","path":"%s","uid":%d,"gid":%d,"mode":%d,"mtime":"2020-01-02T03:04:05Z","atime":"2020-01-02T03:04:05Z"}'`,
		path, os.Getuid(), os.Getgid(), uint32(1<<31|0o750))
}

func TestHelperRestore(t *testing.T) {
	dir := t.TempDir()
	target := t.TempDir()
	if err := os.Chmod(target, 0o777); err != nil {
		t.Fatal(err)
	}
	bin := fakeBin(t, dir, `case $cmd in
ls) `+lsNode("/data/volumes/wa10-v")+` ;;
restore) echo data > "$target/file"; echo '{"message_type":"status","percent_done":0.5}'; echo 'not json'
  echo '{"message_type":"verbose_status","item":"/x"}'; echo '{"message_type":"summary","total_files":1,"files_restored":1,"files_deleted":2}' ;;
esac`)
	res, lines, code := runHelperMain(t, bin, &HelperRequest{Action: ActionRestore, Repo: testRepo(), Snapshot: snap,
		Source: "/data/volumes/wa10-v", Target: target})
	if code != 0 || res.Error != "" || !res.WasEmpty || res.Summary == nil || res.Summary.FilesDeleted != 2 {
		t.Fatalf("code %d result %+v", code, res)
	}
	if len(lines) != 3 || !strings.Contains(lines[0], `"status"`) || !strings.Contains(lines[1], `"summary"`) {
		t.Fatalf("forwarded lines: %q", lines)
	}
	st, err := os.Stat(target)
	if err != nil || st.Mode().Perm() != 0o750 || !st.ModTime().Equal(time.Date(2020, 1, 2, 3, 4, 5, 0, time.UTC)) {
		t.Fatalf("root not fixed: %v %v", st.Mode(), st.ModTime())
	}
	args, _ := os.ReadFile(filepath.Join(dir, "args"))
	for _, want := range []string{
		"-r rest:https://central.example.test:8443/repo/a/b/ --no-lock --no-cache --json --cacert ",
		"ls " + snap + " /data/volumes/wa10-v",
		"restore " + snap + ":/data/volumes/wa10-v --target " + target + " --delete",
	} {
		if !strings.Contains(string(args), want) {
			t.Errorf("args lack %q:\n%s", want, args)
		}
	}
	pw, _ := os.ReadFile(filepath.Join(dir, "pw"))
	cert, _ := os.ReadFile(filepath.Join(dir, "cert"))
	mode, _ := os.ReadFile(filepath.Join(dir, "certmode"))
	if string(pw) != "test-only-pw" || !strings.Contains(string(cert), "PRIVATE KEY") || strings.TrimSpace(string(mode)) != "600" {
		t.Fatalf("secrets: pw %q cert %d bytes mode %q", pw, len(cert), mode)
	}
}

func TestHelperRestoreRefusals(t *testing.T) {
	cases := []struct {
		name, body string
		fill       bool
		want       string
		restore    bool // restore subcommand reached
	}{
		{"source missing", `case $cmd in ls) echo '{"message_type":"snapshot"}';; esac`, false, HErrSourceMissing, false},
		{"not a directory", `case $cmd in ls) echo '{"message_type":"node","type":"file","path":"/data/volumes/wa10-v"}';; esac`, false, HErrNotDir, false},
		{"target not empty", `case $cmd in ls) ` + lsNode("/data/volumes/wa10-v") + `;; esac`, true, HErrTargetNotEmpty, false},
		{"wrong password", `echo '{"message_type":"exit_error","code":12,"message":"Fatal: wrong password or no key found"}' >&2; exit 12`, false, HErrRepository, false},
		{"restic fails", `case $cmd in ls) ` + lsNode("/data/volumes/wa10-v") + `;; restore) exit 1;; esac`, false, HErrRestic, true},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			dir, target := t.TempDir(), t.TempDir()
			if c.fill {
				_ = os.WriteFile(filepath.Join(target, "old"), []byte("x"), 0o600)
			}
			bin := fakeBin(t, dir, c.body)
			res, _, code := runHelperMain(t, bin, &HelperRequest{Action: ActionRestore, Repo: testRepo(), Snapshot: snap,
				Source: "/data/volumes/wa10-v", Target: target})
			if res.Error != c.want || code == 0 {
				t.Fatalf("got %+v code %d", res, code)
			}
			args, _ := os.ReadFile(filepath.Join(dir, "args"))
			if strings.Contains(string(args), "restore ") != c.restore {
				t.Fatalf("restore reached = %v:\n%s", !c.restore, args)
			}
			if c.want == HErrRepository && (res.What != "wrong_password" || len(res.ResticErrors) != 1) {
				t.Fatalf("repository failure: %+v", res)
			}
		})
	}
}

func TestHelperDump(t *testing.T) {
	dir := t.TempDir()
	bin := fakeBin(t, dir, `case $cmd in dump) printf '{"format":1}';; esac`)
	res, _, _ := runHelperMain(t, bin, &HelperRequest{Action: ActionDump, Repo: testRepo(), Snapshot: snap, DumpPath: BundlePath})
	if res.Error != "" || string(res.Content) != `{"format":1}` {
		t.Fatalf("got %+v", res)
	}
	bin = fakeBin(t, t.TempDir(), `echo '{"message_type":"exit_error","code":1,"message":"Fatal: cannot dump file: path \"/ferryway/definition/bundle.json\" not found in snapshot"}' >&2; exit 1`)
	res, _, _ = runHelperMain(t, bin, &HelperRequest{Action: ActionDump, Repo: testRepo(), Snapshot: snap, DumpPath: BundlePath})
	if res.Error != HErrSourceMissing {
		t.Fatalf("got %+v", res)
	}
	res, _, _ = runHelperMain(t, bin, &HelperRequest{Action: ActionDump, Repo: testRepo(), Snapshot: "latest", DumpPath: BundlePath})
	if res.Error != HErrInvalid {
		t.Fatalf("got %+v", res)
	}
}

func TestHelperProbe(t *testing.T) {
	empty, full := t.TempDir(), t.TempDir()
	_ = os.WriteFile(filepath.Join(full, ".hidden"), nil, 0o600)
	res, _, _ := runHelperMain(t, "/nonexistent", &HelperRequest{Action: ActionProbe, Probe: []string{empty, full}})
	if !res.Empty[empty] || res.Empty[full] {
		t.Fatalf("got %+v", res)
	}
}

func TestHelperWriteFiles(t *testing.T) {
	root := t.TempDir()
	same := filepath.Join(root, "compose.yaml")
	_ = os.WriteFile(same, []byte("services: {}\n"), 0o640)
	other := filepath.Join(root, ".env")
	_ = os.WriteFile(other, []byte("A=1\n"), 0o640)
	newFile := filepath.Join(root, "sub", "app.env")
	files := []HelperFile{
		{Path: same, Content: []byte("services: {}\n"), Mode: 0o644},
		{Path: other, Content: []byte("A=2\n"), Mode: 0o600},
		{Path: newFile, Content: []byte("B=1\n"), Mode: 0o600},
	}
	res, _, _ := runHelperMain(t, "/nonexistent", &HelperRequest{Action: ActionWriteFiles, Roots: []string{root}, Files: files})
	if res.Error != HErrFilesDiffer || !slices.Equal(res.Differ, []string{other}) || len(res.Written) != 0 {
		t.Fatalf("got %+v", res)
	}
	if _, err := os.Stat(newFile); err == nil {
		t.Fatal("a file was written without the confirmation")
	}
	res, _, _ = runHelperMain(t, "/nonexistent", &HelperRequest{Action: ActionWriteFiles, Roots: []string{root}, Files: files, Confirm: true})
	if res.Error != "" || !slices.Equal(res.Unchanged, []string{same}) || !slices.Equal(res.Written, []string{other, newFile}) {
		t.Fatalf("got %+v", res)
	}
	if b, _ := os.ReadFile(other); string(b) != "A=2\n" {
		t.Fatalf("content %q", b)
	}
	if st, _ := os.Stat(other); st.Mode().Perm() != 0o640 {
		t.Fatalf("an overwritten file keeps its mode: %v", st.Mode())
	}
	if st, _ := os.Stat(newFile); st.Mode().Perm() != 0o600 {
		t.Fatalf("new file mode %v", st.Mode())
	}
	// A symlink below the root is never followed.
	elsewhere := t.TempDir()
	if err := os.Symlink(elsewhere, filepath.Join(root, "link")); err != nil {
		t.Fatal(err)
	}
	res, _, _ = runHelperMain(t, "/nonexistent", &HelperRequest{Action: ActionWriteFiles, Roots: []string{root}, Confirm: true,
		Files: []HelperFile{{Path: filepath.Join(root, "link", "x"), Content: []byte("x"), Mode: 0o600}}})
	if res.Error != HErrUnsupported {
		t.Fatalf("got %+v", res)
	}
	if _, err := os.Stat(filepath.Join(elsewhere, "x")); err == nil {
		t.Fatal("written through a symlink")
	}
	// Outside the roots.
	res, _, _ = runHelperMain(t, "/nonexistent", &HelperRequest{Action: ActionWriteFiles, Roots: []string{root}, Confirm: true,
		Files: []HelperFile{{Path: filepath.Join(elsewhere, "y"), Content: []byte("y")}}})
	if res.Error != HErrInvalid {
		t.Fatalf("got %+v", res)
	}
}

func TestHelperComposeUp(t *testing.T) {
	dir := t.TempDir()
	bin := fakeBin(t, dir, `echo "compose output with test-only-value" ; echo "error: test-only-value" >&2; exit 0`)
	req := &HelperRequest{Action: ActionComposeUp, Compose: &HelperCompose{Project: "wa10-app", WorkingDir: "/srv/wa10-app",
		ConfigFiles: []string{"/srv/wa10-app/compose.yaml", "/srv/wa10-app/compose.override.yaml"}, EnvFile: "/srv/wa10-app/prod.env"}}
	res, lines, _ := runHelperMain(t, bin, req)
	if res.Error != "" || len(lines) != 1 {
		t.Fatalf("got %+v %q", res, lines)
	}
	args, _ := os.ReadFile(filepath.Join(dir, "args"))
	want := "-p wa10-app --project-directory /srv/wa10-app -f /srv/wa10-app/compose.yaml -f /srv/wa10-app/compose.override.yaml --env-file /srv/wa10-app/prod.env up -d --no-build"
	if strings.TrimSpace(string(args)) != want {
		t.Fatalf("args %q", args)
	}
	bin = fakeBin(t, t.TempDir(), `exit 17`)
	res, _, _ = runHelperMain(t, bin, req)
	if res.Error != HErrCompose || res.ExitCode != 17 {
		t.Fatalf("got %+v", res)
	}
	req.Compose.Project = "Bad Name"
	res, _, _ = runHelperMain(t, bin, req)
	if res.Error != HErrInvalid {
		t.Fatalf("got %+v", res)
	}
}

func TestHelperBadRequest(t *testing.T) {
	var out bytes.Buffer
	if code := HelperMain(nil, strings.NewReader("not json"), &out); code == 0 || !strings.Contains(out.String(), HErrInvalid) {
		t.Fatalf("code %d out %q", code, out.String())
	}
}

// A source restored into a host directory is listed recursively first: a device node or a
// setuid/setgid file refuses it before anything is written (setgid directories pass).
func TestHelperSourcesHostSafety(t *testing.T) {
	src := "/data/binds/srv/wa10-app"
	node := func(typ string, mode uint32) string {
		return fmt.Sprintf(`echo '{"message_type":"node","type":"%s","path":"%s/x","mode":%d}'`, typ, src, mode)
	}
	for _, c := range []struct {
		name, extra, want string
	}{
		{"clean", node("dir", 1<<31|1<<22|0o775) + "; " + node("file", 0o644), ""},
		{"block device", node("dev", 1<<26|0o666), "device_node"},
		{"char device", node("chardev", 1<<26|1<<21|0o666), "device_node"},
		{"setuid", node("file", 1<<23|0o755), "setuid_file"},
		{"setgid", node("file", 1<<22|0o755), "setuid_file"},
	} {
		t.Run(c.name, func(t *testing.T) {
			dir := t.TempDir()
			bin := fakeBin(t, dir, `case "$*" in
*--recursive*) `+lsNode(src)+`; `+c.extra+` ;;
*) `+lsNode(src)+` ;;
esac`)
			req := &HelperRequest{Action: ActionSources, Repo: testRepo(), Snapshot: strings.Repeat("a", 64),
				Sources: []string{src}, HostSources: []string{src}}
			res, _, _ := runHelperMain(t, bin, req)
			if c.want == "" {
				if res.Error != "" {
					t.Fatalf("refused: %+v", res)
				}
				return
			}
			if res.Error != HErrUnsupported || res.What != src+" "+c.want {
				t.Fatalf("got %+v", res)
			}
		})
	}
	// A volume source (no host directory) is not listed recursively.
	dir := t.TempDir()
	bin := fakeBin(t, dir, lsNode("/data/volumes/wa10-v"))
	res, _, _ := runHelperMain(t, bin, &HelperRequest{Action: ActionSources, Repo: testRepo(),
		Snapshot: strings.Repeat("a", 64), Sources: []string{"/data/volumes/wa10-v"}})
	args, _ := os.ReadFile(filepath.Join(dir, "args"))
	if res.Error != "" || strings.Contains(string(args), "--recursive") {
		t.Fatalf("volume source: %+v %s", res, args)
	}
}
