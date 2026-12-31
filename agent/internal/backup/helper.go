package backup

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"syscall"
)

// HelperCommand is the agent subcommand run inside the service container. It
// reads the secrets from stdin, writes the TLS files into the tmpfs at
// HelperRunDir, and replaces itself with restic (exec), so restic is PID 1 and
// receives the signals Docker sends (stage 0 E1, B3).
//
// Arguments: <restic binary> <restic arguments...>. The arguments never hold a
// secret (they are visible in docker inspect); the password reaches restic only
// through the environment of the exec'd process, which docker inspect does not
// show (E1).
const HelperCommand = "backup-helper"

// HelperRunDir is the tmpfs (0700) of the service container.
const HelperRunDir = "/run/fw"

// HelperInput is the single JSON document the agent writes on stdin.
type HelperInput struct {
	Password  string `json:"password"`
	CAPEM     string `json:"ca_pem,omitempty"`     // central CA, for --cacert
	ClientPEM string `json:"client_pem,omitempty"` // node certificate and key, for --tls-client-cert
}

const maxHelperInput = 1 << 20

// ExecFunc replaces the process (syscall.Exec in production).
type ExecFunc func(path string, argv, env []string) error

// HelperMain runs the helper. It returns only on error (exit status).
func HelperMain(args []string, stdin io.Reader, stderr io.Writer, runDir string, exec ExecFunc) int {
	if exec == nil {
		exec = syscall.Exec
	}
	if len(args) == 2 && args[0] == measureCommand {
		_, _ = io.Copy(io.Discard, io.LimitReader(stdin, maxHelperInput))
		return measureMain(args[1], os.Stdout)
	}
	if len(args) < 1 || !filepath.IsAbs(args[0]) {
		fmt.Fprintln(stderr, "backup-helper: usage: backup-helper <restic path> <restic arguments>")
		return 2
	}
	b, err := io.ReadAll(io.LimitReader(stdin, maxHelperInput+1))
	if err != nil || len(b) > maxHelperInput {
		fmt.Fprintln(stderr, "backup-helper: cannot read the input")
		return 2
	}
	var in HelperInput
	if err := json.Unmarshal(b, &in); err != nil || in.Password == "" {
		fmt.Fprintln(stderr, "backup-helper: invalid input")
		return 2
	}
	argv := []string{args[0]}
	if in.CAPEM != "" {
		p := filepath.Join(runDir, "ca.pem")
		if err := os.WriteFile(p, []byte(in.CAPEM), 0o600); err != nil {
			fmt.Fprintln(stderr, "backup-helper: cannot write the CA file")
			return 2
		}
		argv = append(argv, "--cacert", p)
	}
	if in.ClientPEM != "" {
		p := filepath.Join(runDir, "client.pem")
		if err := os.WriteFile(p, []byte(in.ClientPEM), 0o600); err != nil {
			fmt.Fprintln(stderr, "backup-helper: cannot write the client certificate file")
			return 2
		}
		argv = append(argv, "--tls-client-cert", p)
	}
	argv = append(argv, args[1:]...)
	env := []string{
		"PATH=/usr/local/bin:/usr/bin:/bin",
		"HOME=/tmp",
		"TMPDIR=/tmp",
		"RESTIC_CACHE_DIR=/tmp/cache",
		// Without it a non-TTY --json run prints about 10 status lines per second (B3).
		"RESTIC_PROGRESS_FPS=0.5",
		"RESTIC_PASSWORD=" + in.Password,
	}
	err = exec(args[0], argv, env)
	fmt.Fprintln(stderr, "backup-helper: cannot start restic:", err)
	return 2
}
