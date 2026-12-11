package definition

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

const plantedStderr = "fw-planted-stderr-8812"

// fakeCompose writes a shell script standing in for the Compose binary: it
// records its arguments, prints fixed hashes and a JSON config naming env files,
// and writes a planted value to stderr that must never come out of the helper.
func fakeCompose(t *testing.T, dir, wd string, fail string) string {
	t.Helper()
	if _, err := os.Stat("/bin/sh"); err != nil {
		t.Skip("no /bin/sh for the fake Compose script (scratch image)")
	}
	script := `#!/bin/sh
echo "$@" >> ` + dir + `/args.log
echo "` + plantedStderr + `" >&2
case "$*" in
  *"` + fail + `"*) exit 1 ;;
esac
case "$*" in
  *"version --short"*) echo "5.8.0" ;;
  *"--hash"*) printf 'db hash-db\nweb hash-web\n' ;;
  *"--format json"*) cat <<'EOF'
{"name":"fw-app","services":{
 "web":{"build":{"context":"."},"env_file":[{"path":"` + wd + `/app.env","required":true},{"path":"/opt/fw-shared/x.env","required":true}]},
 "db":{"image":"postgres:18","build":null,"scale":0,"env_file":[{"path":"` + wd + `/optional.env","required":false}]},
 "two":{"image":"busybox:1.37","deploy":{"replicas":2}},
 "zero":{"image":"busybox:1.37","deploy":{"replicas":0}},
 "zerovar":{"image":"busybox:1.37","deploy":{"replicas":"${N:-0}"}}}}
EOF
  ;;
esac
`
	p := filepath.Join(dir, "docker-compose")
	if err := os.WriteFile(p, []byte(script), 0o755); err != nil {
		t.Fatal(err)
	}
	return p
}

func project(t *testing.T) (root, wd string) {
	t.Helper()
	root = t.TempDir()
	wd = filepath.Join(root, "fw-app")
	if err := os.MkdirAll(wd, 0o700); err != nil {
		t.Fatal(err)
	}
	for name, content := range map[string]string{
		"compose.yaml": "services:\n  web:\n    env_file: app.env\n",
		".env":         "PW=" + plantedEnv + "\n",
		"app.env":      "TOKEN=" + plantedEnv + "\n",
		"label.env":    "X=1\n",
		"label2.env":   "Y=2\n",
	} {
		if err := os.WriteFile(filepath.Join(wd, name), []byte(content), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	return root, wd
}

func runHelperMain(t *testing.T, req HelperRequest, compose string) (*HelperResponse, string) {
	t.Helper()
	in, _ := json.Marshal(req)
	var out bytes.Buffer
	if code := HelperMain(bytes.NewReader(append(in, '\n')), &out, compose); code != 0 {
		t.Fatalf("exit %d", code)
	}
	var resp HelperResponse
	if err := json.Unmarshal(out.Bytes(), &resp); err != nil {
		t.Fatal(err)
	}
	return &resp, out.String()
}

func TestHelperReadsFilesAndHashes(t *testing.T) {
	root, wd := project(t)
	compose := fakeCompose(t, root, wd, "never-matches")
	resp, raw := runHelperMain(t, HelperRequest{Project: "fw-app", WorkingDir: wd, ConfigFiles: []string{wd + "/compose.yaml"},
		EnvironmentFiles: []string{wd + "/label.env", wd + "/label2.env"}, Mounted: []string{wd}}, compose)
	if resp.Error != "" || resp.ComposeVersion != "5.8.0" || resp.Hashes["web"] != "hash-web" || resp.Hashes["db"] != "hash-db" {
		t.Fatalf("resp %+v", resp)
	}
	roles := map[string]agentv1.FileRole{}
	for _, f := range resp.Files {
		roles[filepath.Base(f.Path)] = f.Role
		if f.SHA256 == "" || f.MtimeUnixMs == 0 {
			t.Fatalf("file %s", f.Path)
		}
	}
	want := map[string]agentv1.FileRole{"compose.yaml": agentv1.FileRole_FILE_ROLE_COMPOSE, "label.env": agentv1.FileRole_FILE_ROLE_ENV_FILE_LABEL,
		"label2.env": agentv1.FileRole_FILE_ROLE_ENV_FILE_LABEL,
		".env":       agentv1.FileRole_FILE_ROLE_DOTENV, "app.env": agentv1.FileRole_FILE_ROLE_SERVICE_ENV_FILE}
	if len(roles) != len(want) {
		t.Fatalf("roles %v", roles)
	}
	for k, v := range want {
		if roles[k] != v {
			t.Fatalf("role of %s: %v", k, roles[k])
		}
	}
	if len(resp.Missing) != 0 || len(resp.EnvFilesOutside) != 1 || resp.EnvFilesOutside[0] != "/opt/fw-shared/x.env" ||
		len(resp.BuildOnly) != 1 || resp.BuildOnly[0] != "web" {
		t.Fatalf("missing %v outside %v build %v", resp.Missing, resp.EnvFilesOutside, resp.BuildOnly)
	}
	if strings.Join(resp.MayNotRun, ",") != "db,zero,zerovar" {
		t.Fatalf("may not run %v", resp.MayNotRun)
	}
	if strings.Contains(raw, plantedStderr) {
		t.Fatal("compose stderr leaked")
	}
	args, _ := os.ReadFile(filepath.Join(root, "args.log"))
	wantArgs := "-p fw-app --project-directory " + wd + " -f " + wd + "/compose.yaml --env-file " + wd + "/label.env --env-file " + wd + "/label2.env config --hash *"
	if !strings.Contains(string(args), wantArgs) {
		t.Fatalf("compose args:\n%s", args)
	}
}

func TestHelperComposeFailureIsACode(t *testing.T) {
	root, wd := project(t)
	compose := fakeCompose(t, root, wd, "--hash")
	resp, raw := runHelperMain(t, HelperRequest{Project: "fw-app", WorkingDir: wd, ConfigFiles: []string{wd + "/compose.yaml"}, Mounted: []string{wd}}, compose)
	if resp.Error != HelperErrComposeHash || len(resp.Hashes) != 0 || strings.Contains(raw, plantedStderr) {
		t.Fatalf("resp %+v", resp)
	}
}

func TestHelperMissingAndUnmounted(t *testing.T) {
	root, wd := project(t)
	compose := fakeCompose(t, root, wd, "never-matches")
	// A config file outside the mounted directories is missing, even if it exists in the container.
	resp, _ := runHelperMain(t, HelperRequest{Project: "fw-app", WorkingDir: wd, ConfigFiles: []string{wd + "/compose.yaml", root + "/elsewhere.yaml"},
		Mounted: []string{wd}}, compose)
	if len(resp.Missing) != 1 || resp.Missing[0] != root+"/elsewhere.yaml" || resp.Hashes != nil {
		t.Fatalf("resp %+v", resp)
	}
	if _, err := os.Stat(filepath.Join(root, "args.log")); err == nil {
		t.Fatal("compose must not run when a config file is missing")
	}
	// A directory is not a regular file.
	resp, _ = runHelperMain(t, HelperRequest{Project: "fw-app", WorkingDir: wd, ConfigFiles: []string{wd}, Mounted: []string{wd}}, compose)
	if len(resp.Missing) != 1 {
		t.Fatalf("resp %+v", resp)
	}
}

func TestHelperSizeLimits(t *testing.T) {
	root, wd := project(t)
	compose := fakeCompose(t, root, wd, "never-matches")
	big := bytes.Repeat([]byte("#"), MaxFileBytes+1)
	if err := os.WriteFile(filepath.Join(wd, "compose.yaml"), big, 0o600); err != nil {
		t.Fatal(err)
	}
	resp, _ := runHelperMain(t, HelperRequest{Project: "fw-app", WorkingDir: wd, ConfigFiles: []string{wd + "/compose.yaml"}, Mounted: []string{wd}}, compose)
	if resp.TooLarge != wd+"/compose.yaml" || len(resp.Files) != 0 {
		t.Fatalf("too large %q", resp.TooLarge)
	}
	// Total over 2 MiB: three files just under 1 MiB each.
	part := bytes.Repeat([]byte("#"), MaxFileBytes-10)
	for _, n := range []string{"a.yaml", "b.yaml", "c.yaml"} {
		if err := os.WriteFile(filepath.Join(wd, n), part, 0o600); err != nil {
			t.Fatal(err)
		}
	}
	resp, _ = runHelperMain(t, HelperRequest{Project: "fw-app", WorkingDir: wd,
		ConfigFiles: []string{wd + "/a.yaml", wd + "/b.yaml", wd + "/c.yaml"}, Mounted: []string{wd}}, compose)
	if resp.TooLarge != wd+"/c.yaml" {
		t.Fatalf("total limit: %q", resp.TooLarge)
	}
}

func TestHelperRejectsBadRequest(t *testing.T) {
	var out bytes.Buffer
	for _, in := range []string{"not json", `{"project":"fw","working_dir":"rel","config_files":["/a"]}`,
		`{"project":"fw","working_dir":"/a/../b","config_files":["/a"]}`, `{"project":"","working_dir":"/a","config_files":["/a"]}`} {
		if code := HelperMain(strings.NewReader(in), &out, "/nonexistent"); code != 2 {
			t.Fatalf("%q: exit %d", in, code)
		}
	}
	if out.Len() != 0 {
		t.Fatal("output on a bad request")
	}
}
