package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

// fakeKey is the second key of the shared test vectors; it is not a real key.
const fakeKey = "AAAQ-EAYE-AUDA-OCAJ-BIFQ-YDIO-B4IB-CEQT-CQKR-MFYY-DENB-WHA5-DYPQ"

const repoID = "01890a5d-ac96-774b-bcce-b302099a8057"

// expectedPassword reads the expected password for fakeKey and repoID from the shared vectors.
func expectedPassword(t *testing.T) string {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("..", "..", "..", "..", "testdata", "key-derivation-vectors.json"))
	if err != nil {
		t.Fatal(err)
	}
	var file struct {
		Vectors []struct {
			MasterKey        string `json:"master_key"`
			RepositoryID     string `json:"repository_id"`
			ExpectedPassword string `json:"expected_password"`
		} `json:"vectors"`
	}
	if err := json.Unmarshal(data, &file); err != nil {
		t.Fatal(err)
	}
	for _, v := range file.Vectors {
		if v.MasterKey == fakeKey && v.RepositoryID == repoID {
			return v.ExpectedPassword
		}
	}
	t.Fatal("vector not found")
	return ""
}

// expectedCatalogPassword reads the catalog password of fakeKey from the shared vectors.
func expectedCatalogPassword(t *testing.T) string {
	t.Helper()
	return expectedFor(t, "ferryway/v1/catalog")
}

// expectedFor reads the password of fakeKey for one label from the shared vectors.
func expectedFor(t *testing.T, label string) string {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("..", "..", "..", "..", "testdata", "key-derivation-vectors.json"))
	if err != nil {
		t.Fatal(err)
	}
	var file struct {
		Vectors []struct {
			MasterKey        string `json:"master_key"`
			Label            string `json:"label"`
			ExpectedPassword string `json:"expected_password"`
		} `json:"vectors"`
	}
	if err := json.Unmarshal(data, &file); err != nil {
		t.Fatal(err)
	}
	for _, v := range file.Vectors {
		if v.MasterKey == fakeKey && v.Label == label && v.ExpectedPassword != "" {
			return v.ExpectedPassword
		}
	}
	t.Fatalf("vector %s not found", label)
	return ""
}

func call(args []string, stdin string, tty bool) (code int, stdout, stderr string) {
	var out, errOut bytes.Buffer
	code = run(args, strings.NewReader(stdin), tty, &out, &errOut)
	return code, out.String(), errOut.String()
}

func TestRepoPassword(t *testing.T) {
	want := expectedPassword(t) + "\n"
	inputs := []string{
		fakeKey + "\n",
		strings.ToLower(fakeKey),
		strings.ReplaceAll(fakeKey, "-", " ") + "\r\n",
	}
	for i, in := range inputs {
		for _, args := range [][]string{
			{"repo-password", "--repository", repoID},
			{"repo-password", "-repository=" + strings.ToUpper(repoID)},
		} {
			code, out, errOut := call(args, in, false)
			if code != 0 || out != want || errOut != "" {
				t.Errorf("input %d %v: code %d, stdout ok %v, stderr %q", i, args, code, out == want, errOut)
			}
		}
	}
}

func TestErrorsNeverEchoTheKey(t *testing.T) {
	compact := strings.ReplaceAll(fakeKey, "-", "")
	cases := []struct {
		name  string
		args  []string
		stdin string
		tty   bool
		code  int
	}{
		{"no command", nil, "", false, 2},
		{"unknown command is the key", []string{fakeKey}, "", false, 2},
		{"key as positional argument", []string{"repo-password", "--repository", repoID, fakeKey}, "", false, 2},
		{"key as unknown flag", []string{"repo-password", "-" + compact}, "", false, 2},
		{"key as repository", []string{"repo-password", "--repository", fakeKey}, "", false, 2},
		{"missing repository", []string{"repo-password"}, fakeKey, false, 2},
		{"terminal", []string{"repo-password", "--repository", repoID}, fakeKey, true, 2},
		{"empty stdin", []string{"repo-password", "--repository", repoID}, "", false, 1},
		{"truncated key", []string{"repo-password", "--repository", repoID}, fakeKey[:60], false, 1},
		{"corrupted key", []string{"repo-password", "--repository", repoID}, "1" + fakeKey[1:], false, 1},
		{"oversized stdin", []string{"repo-password", "--repository", repoID}, strings.Repeat(fakeKey, 100), false, 1},
	}
	for _, c := range cases {
		code, out, errOut := call(c.args, c.stdin, c.tty)
		if code != c.code {
			t.Errorf("%s: code %d, want %d", c.name, code, c.code)
		}
		if out != "" {
			t.Errorf("%s: unexpected stdout", c.name)
		}
		if errOut == "" {
			t.Errorf("%s: no error message", c.name)
		}
		for _, secret := range []string{fakeKey, compact, fakeKey[:20], compact[:20], strings.ToLower(compact[:20])} {
			if strings.Contains(errOut, secret) {
				t.Errorf("%s: error output contains key material", c.name)
			}
		}
	}
}

func TestHelp(t *testing.T) {
	for _, args := range [][]string{{"help"}, {"--help"}, {"repo-password", "-h"}} {
		code, out, _ := call(args, "", true)
		if code != 0 || !strings.Contains(out, "repo-password") {
			t.Errorf("%v: code %d", args, code)
		}
	}
}

func TestCatalogPassword(t *testing.T) {
	want := expectedCatalogPassword(t) + "\n"
	for i, in := range []string{fakeKey + "\n", strings.ToLower(fakeKey)} {
		code, out, errOut := call([]string{"catalog-password"}, in, false)
		if code != 0 || out != want || errOut != "" {
			t.Errorf("input %d: code %d, stdout ok %v, stderr %q", i, code, out == want, errOut)
		}
	}
	if out := expectedPassword(t); out+"\n" == want {
		t.Error("catalog and repository passwords must differ")
	}
}

func TestCatalogPasswordRefusals(t *testing.T) {
	compact := strings.ReplaceAll(fakeKey, "-", "")
	cases := []struct {
		name  string
		args  []string
		stdin string
		tty   bool
		code  int
	}{
		{"key as argument", []string{"catalog-password", fakeKey}, "", false, 2},
		{"unknown flag is the key", []string{"catalog-password", "--" + compact}, "", false, 2},
		{"terminal", []string{"catalog-password"}, fakeKey, true, 2},
		{"empty input", []string{"catalog-password"}, "", false, 1},
		{"bad key", []string{"catalog-password"}, compact[:51] + "1", false, 1},
	}
	for _, tc := range cases {
		code, out, errOut := call(tc.args, tc.stdin, tc.tty)
		if code != tc.code || out != "" {
			t.Errorf("%s: code %d (want %d), stdout %q", tc.name, code, tc.code, out)
		}
		if strings.Contains(errOut, compact) || strings.Contains(errOut, fakeKey) || strings.Contains(errOut, compact[:20]) {
			t.Errorf("%s: stderr echoes the key", tc.name)
		}
	}
}

func TestPortainerBackupPassword(t *testing.T) {
	want := expectedFor(t, "ferryway/v1/portainer-backup/"+repoID) + "\n"
	for _, id := range []string{repoID, strings.ToUpper(repoID)} {
		code, out, errOut := call([]string{"portainer-backup-password", "--instance", id}, fakeKey, false)
		if code != 0 || out != want || errOut != "" {
			t.Errorf("%s: code %d, stdout ok %v, stderr %q", id, code, out == want, errOut)
		}
	}
	compact := strings.ReplaceAll(fakeKey, "-", "")
	for _, args := range [][]string{
		{"portainer-backup-password"},
		{"portainer-backup-password", "--repository", repoID},
		{"portainer-backup-password", "--instance", fakeKey},
		{"portainer-backup-password", "--instance", repoID, compact},
	} {
		code, out, errOut := call(args, fakeKey, false)
		if code != 2 || out != "" || errOut == "" {
			t.Errorf("%d arguments: code %d, stdout %q", len(args), code, out)
		}
		if strings.Contains(errOut, compact[:20]) || strings.Contains(errOut, fakeKey[:20]) {
			t.Error("stderr echoes the key")
		}
	}
}
