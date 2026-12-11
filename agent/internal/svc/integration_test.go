//go:build integration && linux

// Integration test against a real Docker Engine, run by `./dev go-it` as a
// compiled test binary inside a container of the agent image (see the
// definition package's integration test for the layout). FW_IT_IMAGE names the
// agent image; the directory of the test binary must exist at the same path on
// the engine's host, because the binary mounts itself into a service container
// and runs there as the probe.
//
// Seccomp check: inside a service container (CapDrop ALL + DAC_READ_SEARCH),
// name_to_handle_at on the /tmp tmpfs succeeds with Docker's default profile
// (control run) and both name_to_handle_at and open_by_handle_at fail with EPERM
// with the service profile. Whether open_by_handle_at itself succeeds in the
// control run depends on the kernel: on Linux 7.0 (Ubuntu) it answered EPERM
// even in a privileged container, so the control rests on name_to_handle_at
// and the open result is only logged.
package svc

import (
	"bytes"
	"context"
	"encoding/json"
	"flag"
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"

	"github.com/moby/moby/client"
	"golang.org/x/sys/unix"
)

var (
	probeFlag = flag.Bool("fw-probe", false, "run the file-handle probe and exit (service container side)")
	probePath = flag.String("fw-probe-path", "/tmp", "directory the probe takes a handle of")
)

type probeResult struct {
	Name int `json:"name_to_handle_at"` // errno, 0 on success
	Open int `json:"open_by_handle_at"`
}

func TestMain(m *testing.M) {
	flag.Parse()
	if *probeFlag {
		_ = json.NewEncoder(os.Stdout).Encode(probe())
		os.Exit(0)
	}
	os.Exit(m.Run())
}

// probe calls name_to_handle_at on /tmp, then open_by_handle_at with the handle
// (a zeroed one when the first call failed): the errno of each call.
func probe() probeResult {
	var res probeResult
	handle, _, err := unix.NameToHandleAt(unix.AT_FDCWD, *probePath, 0)
	res.Name = errno(err)
	if err != nil {
		handle = unix.NewFileHandle(1, make([]byte, 8))
	}
	mfd, err := unix.Open(*probePath, unix.O_RDONLY|unix.O_DIRECTORY, 0)
	if err != nil {
		res.Open = -1
		return res
	}
	defer unix.Close(mfd)
	fd, err := unix.OpenByHandleAt(mfd, handle, unix.O_RDONLY)
	res.Open = errno(err)
	if err == nil {
		unix.Close(fd)
	}
	return res
}

func errno(err error) int {
	if err == nil {
		return 0
	}
	if e, ok := err.(syscall.Errno); ok {
		return int(e)
	}
	return -1
}

func TestIntegrationSeccompBlocksFileHandles(t *testing.T) {
	image := os.Getenv("FW_IT_IMAGE")
	if image == "" {
		t.Skip("FW_IT_IMAGE not set")
	}
	dc, err := client.New(client.FromEnv)
	if err != nil {
		t.Fatal(err)
	}
	defer dc.Close()
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Minute)
	defer cancel()
	run := func(name string, dockerDefault bool) probeResult {
		t.Helper()
		out, err := (&Runner{API: dc}).Run(ctx, Spec{
			Name: name, Image: image, Cmd: []string{exe, "-fw-probe"},
			Binds:  []Bind{{Path: filepath.Dir(exe), ReadOnly: true}},
			CapAdd: []string{"DAC_READ_SEARCH"}, Stdin: []byte("{}\n"), MaxStdout: 4096, Timeout: time.Minute,
			dockerSeccomp: dockerDefault,
		})
		if err != nil {
			t.Fatalf("%s: %v", name, err)
		}
		var r probeResult
		if err := json.Unmarshal(bytes.TrimSpace(out), &r); err != nil {
			t.Fatalf("%s: %v: %q", name, err, out)
		}
		return r
	}
	control := run("fw-it-svc-probe-docker", true)
	t.Logf("Docker default profile: %+v", control)
	if control.Name != 0 {
		t.Fatalf("control run: name_to_handle_at must succeed with Docker's default profile: %+v", control)
	}
	got := run("fw-it-svc-probe-ferryway", false)
	t.Logf("service profile: %+v", got)
	if got.Name != int(syscall.EPERM) || got.Open != int(syscall.EPERM) {
		t.Fatalf("service profile must refuse both calls with EPERM: %+v", got)
	}
}
