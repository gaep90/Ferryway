package restore

import (
	"bufio"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"syscall"
	"time"

	"ferryway/agent/internal/definition"
)

// HelperCommand is the agent subcommand run inside a restore service container.
const HelperCommand = "restore-helper"

// Binaries in the agent image.
const (
	AgentBinary  = "/usr/local/bin/ferryway-agent"
	ResticBinary = "/usr/local/bin/restic" // added to the image with the backup stage
)

// Helper actions.
const (
	ActionProbe      = "probe"       // are these mount points empty? (no secrets, no network)
	ActionRestore    = "restore"     // restic restore <snap>:<source> into <target>, then fix the root
	ActionDump       = "dump"        // restic dump <snap> <path>
	ActionWriteFiles = "write-files" // write definition files under mounted roots
	ActionComposeUp  = "compose-up"  // Compose up -d --no-build for a project
)

// Helper error codes (in HelperResult.Error).
const (
	HErrInvalid        = "invalid_request"
	HErrSourceMissing  = "source_missing"
	HErrNotDir         = "source_not_directory"
	HErrTargetNotEmpty = "target_not_empty"
	HErrRepository     = "repository"
	HErrRestic         = "restic"
	HErrRootFix        = "root_fix_failed"
	HErrUnsupported    = "unsupported_path"
	HErrFilesDiffer    = "files_differ"
	HErrWrite          = "write_failed"
	HErrCompose        = "compose_failed"
	HErrTooLarge       = "too_large"
	HErrInterrupted    = "interrupted"
)

// Limits.
const (
	maxHelperRequest = 16 << 20
	MaxDumpBytes     = 8 << 20
	maxResticLine    = 1 << 20
	maxStderrKept    = 20
)

// MessageResult is the message_type of the helper's last stdout line.
const MessageResult = "ferryway_result"

// HelperRepo is the read-only access to a repository. Secret: it only travels on the
// service container's stdin and is written to its tmpfs.
type HelperRepo struct {
	URL       string `json:"url"`
	Password  string `json:"password"`
	ClientPEM string `json:"client_pem"` // certificate and private key
	CAPEM     string `json:"ca_pem"`
}

// HelperFile is one definition file to write.
type HelperFile struct {
	Path    string `json:"path"`
	Content []byte `json:"content"`
	Mode    uint32 `json:"mode"` // permission bits of a new file
}

// HelperCompose names a Compose project to start.
type HelperCompose struct {
	Project     string   `json:"project"`
	WorkingDir  string   `json:"working_dir"`
	ConfigFiles []string `json:"config_files"`
	EnvFile     string   `json:"env_file,omitempty"`
}

// HelperRequest is the one JSON document the agent writes on the helper's stdin.
type HelperRequest struct {
	Action        string         `json:"action"`
	Repo          *HelperRepo    `json:"repo,omitempty"`
	Snapshot      string         `json:"snapshot,omitempty"`
	Source        string         `json:"source,omitempty"` // path inside the snapshot
	Target        string         `json:"target,omitempty"` // mount point inside the container
	AllowNonEmpty bool           `json:"allow_non_empty,omitempty"`
	Probe         []string       `json:"probe,omitempty"`
	DumpPath      string         `json:"dump_path,omitempty"`
	Roots         []string       `json:"roots,omitempty"` // write-files: mounted directories
	Files         []HelperFile   `json:"files,omitempty"`
	Confirm       bool           `json:"confirm,omitempty"`
	Compose       *HelperCompose `json:"compose,omitempty"`
}

// RestoreSummary is restic's restore summary (keys omitted when zero, so all optional).
type RestoreSummary struct {
	TotalFiles    uint64 `json:"total_files"`
	FilesRestored uint64 `json:"files_restored"`
	FilesSkipped  uint64 `json:"files_skipped"`
	FilesDeleted  uint64 `json:"files_deleted"`
	TotalBytes    uint64 `json:"total_bytes"`
	BytesRestored uint64 `json:"bytes_restored"`
}

// HelperResult is the helper's last stdout line.
type HelperResult struct {
	MessageType string          `json:"message_type"`
	Error       string          `json:"error,omitempty"`
	What        string          `json:"what,omitempty"` // a path or a code; never content
	ExitCode    int             `json:"exit_code,omitempty"`
	Empty       map[string]bool `json:"empty,omitempty"`
	WasEmpty    bool            `json:"was_empty,omitempty"`
	Summary     *RestoreSummary `json:"summary,omitempty"`
	Content     []byte          `json:"content,omitempty"`
	Written     []string        `json:"written,omitempty"`
	Unchanged   []string        `json:"unchanged,omitempty"`
	Differ      []string        `json:"differ,omitempty"`
	// ResticErrors are restic's own fatal messages (paths and codes, no secrets: restic
	// never prints the password and masks URL credentials). Logged by the agent, never
	// sent to the central.
	ResticErrors []string `json:"restic_errors,omitempty"`
}

// HelperMain runs the helper: one request on stdin, JSON lines on stdout, the last one
// a HelperResult. args are the arguments after the subcommand.
func HelperMain(args []string, stdin io.Reader, stdout io.Writer) int {
	fl := flag.NewFlagSet(HelperCommand, flag.ContinueOnError)
	fl.SetOutput(io.Discard)
	restic := fl.String("restic", ResticBinary, "restic binary")
	compose := fl.String("compose", definition.ComposeBinary, "Compose binary")
	tmp := fl.String("tmp", "/tmp", "tmpfs directory for the certificate files")
	if err := fl.Parse(args); err != nil {
		return 2
	}
	var req HelperRequest
	dec := json.NewDecoder(io.LimitReader(stdin, maxHelperRequest))
	if err := dec.Decode(&req); err != nil {
		return emit(stdout, &HelperResult{Error: HErrInvalid})
	}
	h := &helperRun{req: &req, out: stdout, restic: *restic, compose: *compose, tmp: *tmp}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	return emit(stdout, h.do(ctx))
}

func emit(w io.Writer, r *HelperResult) int {
	r.MessageType = MessageResult
	enc := json.NewEncoder(w)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(r); err != nil {
		return 1
	}
	if r.Error != "" {
		return 3
	}
	return 0
}

type helperRun struct {
	req     *HelperRequest
	out     io.Writer
	outMu   sync.Mutex
	restic  string
	compose string
	tmp     string
}

func (h *helperRun) do(ctx context.Context) *HelperResult {
	r := h.req
	switch r.Action {
	case ActionProbe:
		return h.probe()
	case ActionRestore:
		if r.Repo == nil || !isAbsClean(r.Source) || !isAbsClean(r.Target) || !snapshotPattern.MatchString(r.Snapshot) {
			return &HelperResult{Error: HErrInvalid}
		}
		return h.restore(ctx)
	case ActionDump:
		if r.Repo == nil || !isAbsClean(r.DumpPath) || !snapshotPattern.MatchString(r.Snapshot) {
			return &HelperResult{Error: HErrInvalid}
		}
		return h.dump(ctx)
	case ActionWriteFiles:
		return h.writeFiles()
	case ActionComposeUp:
		return h.composeUp(ctx)
	}
	return &HelperResult{Error: HErrInvalid}
}

func (h *helperRun) probe() *HelperResult {
	res := &HelperResult{Empty: map[string]bool{}}
	for _, p := range h.req.Probe {
		if !isAbsClean(p) {
			return &HelperResult{Error: HErrInvalid}
		}
		empty, err := dirEmpty(p)
		if err != nil {
			return &HelperResult{Error: HErrUnsupported, What: p}
		}
		res.Empty[p] = empty
	}
	return res
}

func dirEmpty(p string) (bool, error) {
	f, err := os.Open(p)
	if err != nil {
		return false, err
	}
	defer f.Close()
	names, err := f.Readdirnames(1)
	if errors.Is(err, io.EOF) {
		return true, nil
	}
	if err != nil {
		return false, err
	}
	return len(names) == 0, nil
}

// resticEnv writes the certificate files to the tmpfs and returns the environment and
// the global arguments of every restic call.
func (h *helperRun) resticEnv() ([]string, []string, error) {
	dir := filepath.Join(h.tmp, "fw")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, nil, err
	}
	client, ca := filepath.Join(dir, "client.pem"), filepath.Join(dir, "ca.pem")
	if err := os.WriteFile(client, []byte(h.req.Repo.ClientPEM), 0o600); err != nil {
		return nil, nil, err
	}
	if err := os.WriteFile(ca, []byte(h.req.Repo.CAPEM), 0o600); err != nil {
		return nil, nil, err
	}
	env := []string{"PATH=/usr/local/bin:/usr/bin:/bin", "HOME=" + h.tmp, "TMPDIR=" + h.tmp,
		"RESTIC_PASSWORD=" + h.req.Repo.Password, "RESTIC_PROGRESS_FPS=0.5"}
	args := []string{"-r", h.req.Repo.URL, "--no-lock", "--no-cache", "--json"}
	if h.req.Repo.CAPEM != "" {
		args = append(args, "--cacert", ca)
	}
	if h.req.Repo.ClientPEM != "" {
		args = append(args, "--tls-client-cert", client)
	}
	return env, args, nil
}

// resticRun runs restic; each stdout line goes to onLine, stderr exit_error messages are
// collected. It returns the exit code (-1 when restic could not run).
func (h *helperRun) resticRun(ctx context.Context, env, args []string, onLine func([]byte) error) (int, []string, error) {
	cmd := exec.Command(h.restic, args...)
	cmd.Env = env
	cmd.Dir = "/"
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return -1, nil, err
	}
	stderr, err := cmd.StderrPipe()
	if err != nil {
		return -1, nil, err
	}
	if err := cmd.Start(); err != nil {
		return -1, nil, err
	}
	// A cancelled helper (SIGINT/SIGTERM from the agent) interrupts restic: restic
	// ends a run on SIGINT (spikes/stage6 B3); a read-only restore holds no lock.
	stopWatch := context.AfterFunc(ctx, func() { _ = cmd.Process.Signal(syscall.SIGINT) })
	defer stopWatch()
	var errs []string
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		sc := bufio.NewScanner(stderr)
		sc.Buffer(make([]byte, 64<<10), maxResticLine)
		for sc.Scan() {
			var m struct {
				MessageType string `json:"message_type"`
				Message     string `json:"message"`
			}
			if json.Unmarshal(sc.Bytes(), &m) == nil && m.MessageType == "exit_error" && len(errs) < maxStderrKept {
				errs = append(errs, firstLine(m.Message))
			}
		}
	}()
	var lineErr error
	sc := bufio.NewScanner(stdout)
	sc.Buffer(make([]byte, 64<<10), MaxDumpBytes+1)
	for sc.Scan() {
		if lineErr == nil && onLine != nil {
			lineErr = onLine(sc.Bytes())
		}
	}
	if err := sc.Err(); err != nil && lineErr == nil {
		lineErr = err
	}
	_, _ = io.Copy(io.Discard, stdout)
	wg.Wait()
	err = cmd.Wait()
	code := 0
	if err != nil {
		var ee *exec.ExitError
		if !errors.As(err, &ee) {
			return -1, errs, err
		}
		code = ee.ExitCode()
		if code < 0 {
			code = 128 + int(syscall.SIGKILL)
		}
	}
	return code, errs, lineErr
}

// rootNode is the snapshot node of the restored directory.
type rootNode struct {
	Type  string    `json:"type"`
	Path  string    `json:"path"`
	UID   int       `json:"uid"`
	GID   int       `json:"gid"`
	Mode  uint32    `json:"mode"` // Go os.FileMode bits
	Mtime time.Time `json:"mtime"`
	Atime time.Time `json:"atime"`
	MType string    `json:"message_type"`
}

func repoFailure(code int, errs []string) *HelperResult {
	what := fmt.Sprintf("restic_exit_%d", code)
	if code == 10 {
		what = "repository_missing"
	} else if code == 12 {
		what = "wrong_password"
	}
	return &HelperResult{Error: HErrRepository, What: what, ExitCode: code, ResticErrors: errs}
}

func (h *helperRun) restore(ctx context.Context) *HelperResult {
	r := h.req
	env, global, err := h.resticEnv()
	if err != nil {
		return &HelperResult{Error: HErrInvalid, What: "tmpfs"}
	}
	// 1. The directory itself, first node of "ls --json <snap> <dir>" (spikes/stage10 R1).
	var root *rootNode
	code, errs, err := h.resticRun(ctx, env, append(slices.Clone(global), "ls", r.Snapshot, r.Source), func(line []byte) error {
		var n rootNode
		if root == nil && json.Unmarshal(line, &n) == nil && n.MType == "node" && n.Path == r.Source {
			root = &n
		}
		return nil
	})
	if ctx.Err() != nil {
		return &HelperResult{Error: HErrInterrupted}
	}
	if err != nil || code != 0 {
		return repoFailure(code, errs)
	}
	if root == nil {
		return &HelperResult{Error: HErrSourceMissing, What: r.Source}
	}
	if root.Type != "dir" {
		return &HelperResult{Error: HErrNotDir, What: r.Source}
	}
	// 2. Never overwrite a non-empty target without the explicit confirmation.
	empty, err := dirEmpty(r.Target)
	if err != nil {
		return &HelperResult{Error: HErrUnsupported, What: r.Target}
	}
	if !empty && !r.AllowNonEmpty {
		return &HelperResult{Error: HErrTargetNotEmpty, What: r.Target}
	}
	// 3. restore --delete: identical content, modes, owners, times and links below the
	// root (spikes/stage0 C3, stage10 R1). Status and summary lines are forwarded.
	res := &HelperResult{WasEmpty: empty}
	args := append(slices.Clone(global), "restore", r.Snapshot+":"+r.Source, "--target", r.Target, "--delete")
	code, errs, err = h.resticRun(ctx, env, args, func(line []byte) error {
		var m struct {
			MessageType string `json:"message_type"`
		}
		if json.Unmarshal(line, &m) != nil {
			return nil
		}
		switch m.MessageType {
		case "summary":
			var s RestoreSummary
			if json.Unmarshal(line, &s) == nil {
				res.Summary = &s
			}
			h.forward(line)
		case "status", "error":
			h.forward(line)
		}
		return nil
	})
	if ctx.Err() != nil {
		return &HelperResult{Error: HErrInterrupted, ExitCode: code}
	}
	if err != nil || code != 0 {
		if code == 10 || code == 12 {
			return repoFailure(code, errs)
		}
		return &HelperResult{Error: HErrRestic, What: fmt.Sprintf("restic_exit_%d", code), ExitCode: code, ResticErrors: errs}
	}
	// 4. restic leaves the target root as it was (R1): owner, mode and times from the copy.
	if err := fixRoot(r.Target, root); err != nil {
		return &HelperResult{Error: HErrRootFix, What: r.Target, Summary: res.Summary}
	}
	return res
}

// forward writes one restic JSON line to stdout (status, error, summary only).
func (h *helperRun) forward(line []byte) {
	h.outMu.Lock()
	defer h.outMu.Unlock()
	_, _ = h.out.Write(append(bytes.TrimSpace(line), '\n'))
}

// fixRoot applies the snapshot's owner, mode (special bits included) and times.
func fixRoot(p string, n *rootNode) error {
	if err := os.Lchown(p, n.UID, n.GID); err != nil {
		return err
	}
	if err := os.Chmod(p, goMode(n.Mode)); err != nil {
		return err
	}
	at := n.Atime
	if at.IsZero() {
		at = n.Mtime
	}
	return os.Chtimes(p, at, n.Mtime)
}

// goMode keeps the permission and special bits of a Go FileMode as stored by restic.
func goMode(m uint32) fs.FileMode {
	fm := fs.FileMode(m)
	return fm.Perm() | fm&(fs.ModeSetuid|fs.ModeSetgid|fs.ModeSticky)
}

func (h *helperRun) dump(ctx context.Context) *HelperResult {
	env, global, err := h.resticEnv()
	if err != nil {
		return &HelperResult{Error: HErrInvalid, What: "tmpfs"}
	}
	// "dump" writes raw content (not JSON lines): collect it bounded.
	var buf bytes.Buffer
	cmd := exec.Command(h.restic, append(slices.Clone(global), "dump", h.req.Snapshot, h.req.DumpPath)...)
	cmd.Env, cmd.Dir = env, "/"
	cmd.Stdout = &limitWriter{buf: &buf, max: MaxDumpBytes}
	stderr := &bytes.Buffer{}
	cmd.Stderr = &limitWriter{buf: stderr, max: 64 << 10}
	if err := cmd.Start(); err != nil {
		return &HelperResult{Error: HErrRestic, What: "start"}
	}
	stopWatch := context.AfterFunc(ctx, func() { _ = cmd.Process.Signal(syscall.SIGINT) })
	defer stopWatch()
	err = cmd.Wait()
	if ctx.Err() != nil {
		return &HelperResult{Error: HErrInterrupted}
	}
	var errs []string
	for _, l := range strings.Split(stderr.String(), "\n") {
		var m struct {
			MessageType string `json:"message_type"`
			Message     string `json:"message"`
		}
		if json.Unmarshal([]byte(l), &m) == nil && m.MessageType == "exit_error" {
			errs = append(errs, firstLine(m.Message))
		}
	}
	if err != nil {
		var ee *exec.ExitError
		code := -1
		if errors.As(err, &ee) {
			code = ee.ExitCode()
		}
		if errors.Is(err, errLimit) || buf.Len() >= MaxDumpBytes {
			return &HelperResult{Error: HErrTooLarge, What: h.req.DumpPath}
		}
		if code == 10 || code == 12 {
			return repoFailure(code, errs)
		}
		for _, m := range errs {
			if strings.Contains(m, "not found") {
				return &HelperResult{Error: HErrSourceMissing, What: h.req.DumpPath, ExitCode: code}
			}
		}
		return &HelperResult{Error: HErrRepository, What: fmt.Sprintf("restic_exit_%d", code), ExitCode: code, ResticErrors: errs}
	}
	return &HelperResult{Content: buf.Bytes()}
}

var errLimit = errors.New("output limit")

type limitWriter struct {
	buf *bytes.Buffer
	max int
}

func (l *limitWriter) Write(p []byte) (int, error) {
	if l.buf.Len()+len(p) > l.max {
		return 0, errLimit
	}
	return l.buf.Write(p)
}

// writeFiles writes the definition files. A path must be inside one of the mounted
// roots; no component below the root may be a symlink; an existing file that is not a
// regular file is refused; a different existing file needs the confirmation (nothing is
// written otherwise); an identical one is left alone.
func (h *helperRun) writeFiles() *HelperResult {
	r := h.req
	for _, root := range r.Roots {
		if !isAbsClean(root) {
			return &HelperResult{Error: HErrInvalid}
		}
	}
	res := &HelperResult{}
	type plan struct {
		f      HelperFile
		exists bool
	}
	var todo []plan
	for _, f := range r.Files {
		if !isAbsClean(f.Path) || !slices.ContainsFunc(r.Roots, func(root string) bool { return f.Path != root && within(f.Path, root) }) {
			return &HelperResult{Error: HErrInvalid}
		}
		root := ""
		for _, rt := range r.Roots {
			if within(f.Path, rt) && len(rt) > len(root) {
				root = rt
			}
		}
		if err := noSymlinkBelow(root, filepath.Dir(f.Path)); err != nil {
			return &HelperResult{Error: HErrUnsupported, What: f.Path}
		}
		st, err := os.Lstat(f.Path)
		switch {
		case errors.Is(err, fs.ErrNotExist):
			todo = append(todo, plan{f: f})
		case err != nil || !st.Mode().IsRegular():
			return &HelperResult{Error: HErrUnsupported, What: f.Path}
		default:
			cur, err := os.ReadFile(f.Path)
			if err != nil {
				return &HelperResult{Error: HErrUnsupported, What: f.Path}
			}
			if sha256.Sum256(cur) == sha256.Sum256(f.Content) {
				res.Unchanged = append(res.Unchanged, f.Path)
				continue
			}
			res.Differ = append(res.Differ, f.Path)
			todo = append(todo, plan{f: f, exists: true})
		}
	}
	if len(res.Differ) > 0 && !r.Confirm {
		res.Error, res.What = HErrFilesDiffer, ""
		return res
	}
	for _, p := range todo {
		if err := writeOne(p.f, p.exists); err != nil {
			res.Error, res.What = HErrWrite, p.f.Path
			return res
		}
		res.Written = append(res.Written, p.f.Path)
	}
	return res
}

// noSymlinkBelow checks every existing component of dir below root is a directory.
func noSymlinkBelow(root, dir string) error {
	rel, err := filepath.Rel(root, dir)
	if err != nil || strings.HasPrefix(rel, "..") {
		return errors.New("outside root")
	}
	p := root
	for _, part := range strings.Split(rel, string(filepath.Separator)) {
		if part == "." || part == "" {
			continue
		}
		p = filepath.Join(p, part)
		st, err := os.Lstat(p)
		if errors.Is(err, fs.ErrNotExist) {
			return nil // created below, as a directory
		}
		if err != nil || !st.IsDir() {
			return errors.New("not a directory")
		}
	}
	return nil
}

func writeOne(f HelperFile, exists bool) error {
	if err := os.MkdirAll(filepath.Dir(f.Path), 0o755); err != nil {
		return err
	}
	flags := os.O_WRONLY | syscall.O_NOFOLLOW
	if exists {
		flags |= os.O_TRUNC // keeps the existing owner and mode
	} else {
		flags |= os.O_CREATE | os.O_EXCL
	}
	mode := fs.FileMode(f.Mode).Perm()
	if mode == 0 {
		mode = 0o600
	}
	fh, err := os.OpenFile(f.Path, flags, mode)
	if err != nil {
		return err
	}
	if _, err := fh.Write(f.Content); err != nil {
		fh.Close()
		return err
	}
	if err := fh.Sync(); err != nil {
		fh.Close()
		return err
	}
	return fh.Close()
}

// composeUp starts the project with the pinned Compose binary (spikes/stage0 C8, stage4
// K13, stage10 R2): "-p <project> --project-directory <dir> -f <file>... [--env-file <f>]
// up -d --no-build". Its output is discarded: Compose errors can quote file lines and
// values. Only the exit code is reported.
func (h *helperRun) composeUp(ctx context.Context) *HelperResult {
	c := h.req.Compose
	if c == nil || !composeProjectPattern.MatchString(c.Project) || !isAbsClean(c.WorkingDir) || len(c.ConfigFiles) == 0 {
		return &HelperResult{Error: HErrInvalid}
	}
	args := []string{"-p", c.Project, "--project-directory", c.WorkingDir}
	for _, f := range c.ConfigFiles {
		if !isAbsClean(f) {
			return &HelperResult{Error: HErrInvalid}
		}
		args = append(args, "-f", f)
	}
	if c.EnvFile != "" {
		if !isAbsClean(c.EnvFile) {
			return &HelperResult{Error: HErrInvalid}
		}
		args = append(args, "--env-file", c.EnvFile)
	}
	args = append(args, "up", "-d", "--no-build")
	cmd := exec.Command(h.compose, args...)
	cmd.Dir = "/"
	cmd.Env = []string{"PATH=/usr/local/bin:/usr/bin:/bin", "HOME=" + h.tmp}
	cmd.Stdout, cmd.Stderr = io.Discard, io.Discard
	if err := cmd.Start(); err != nil {
		return &HelperResult{Error: HErrCompose, ExitCode: -1}
	}
	stopWatch := context.AfterFunc(ctx, func() { _ = cmd.Process.Signal(syscall.SIGINT) })
	defer stopWatch()
	if err := cmd.Wait(); err != nil {
		code := -1
		var ee *exec.ExitError
		if errors.As(err, &ee) {
			code = ee.ExitCode()
		}
		if ctx.Err() != nil {
			return &HelperResult{Error: HErrInterrupted, ExitCode: code}
		}
		return &HelperResult{Error: HErrCompose, ExitCode: code}
	}
	return &HelperResult{}
}

func isAbsClean(p string) bool { return p != "" && filepath.IsAbs(p) && filepath.Clean(p) == p }

// within reports whether p is dir or below it.
func within(p, dir string) bool {
	return p == dir || dir == "/" || strings.HasPrefix(p, dir+"/")
}
