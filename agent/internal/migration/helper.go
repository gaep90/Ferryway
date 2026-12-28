package migration

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"io/fs"
	"net/netip"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"syscall"
	"time"

	"golang.org/x/sys/unix"

	"ferryway/agent/internal/restore"
)

// HelperCommand is the agent subcommand run inside a migration service container.
const HelperCommand = "migration-helper"

// Helper actions.
const (
	// ActionProbe measures and reads the host (both checks): sizes of mounted volumes and
	// host paths, the host's network view, bind paths, free space, empty mount points. No
	// secret, no network; host / read-only at /host, DAC_READ_SEARCH.
	ActionProbe = "probe"
	// ActionARP runs duplicate address detection for IPv4 addresses (NET_RAW only, joined
	// to the probed network).
	ActionARP = "arp"
	// ActionExport stores the framed image stream of stdin as one snapshot.
	ActionExport = "export"
	// ActionScan reads an image tar from the repository: bytes, sha256, the names a load
	// would apply (import, pass 1).
	ActionScan = "scan"
	// ActionDump writes the image tar to stdout; the JSON lines go to stderr (pass 2).
	ActionDump = "dump"
)

// Helper error codes (HelperResult.Error).
const (
	HErrInvalid    = "invalid_request"
	HErrRepository = "repository"
	HErrRestic     = "restic"
	HErrStream     = "stream"
	HErrTar        = "tar"
	HErrNotFound   = "not_found"
	HErrARP        = "arp"
	HErrTmpfs      = "tmpfs"
)

const (
	maxRequest = 16 << 20
	// FIFO of the export carrier, on the service container's tmpfs.
	exportFIFO = "/tmp/fw-image.fifo"
)

// SizeItem is one item to measure.
type SizeItem struct {
	Key  string `json:"key"`
	Path string `json:"path"`           // a mount point in the container, or a host path when Host
	Host bool   `json:"host,omitempty"` // resolve under the host root (bind folders)
}

// Request is the JSON line a helper reads first.
type Request struct {
	Action string              `json:"action"`
	Repo   *restore.HelperRepo `json:"repo,omitempty"`
	// probe
	Sizes    []SizeItem `json:"sizes,omitempty"`
	HostView bool       `json:"host_view,omitempty"`
	Paths    []string   `json:"paths,omitempty"`  // host paths to classify
	Statfs   []string   `json:"statfs,omitempty"` // host paths: free space of the nearest existing parent
	Empty    []string   `json:"empty,omitempty"`  // mount points: empty?
	// arp
	IPv4  []string `json:"ipv4,omitempty"`
	Tries int      `json:"tries,omitempty"`
	// export
	Host     string   `json:"host,omitempty"`
	Tags     []string `json:"tags,omitempty"`
	Filename string   `json:"filename,omitempty"` // /images/<id hex>.tar
	// scan, dump
	Snapshot string `json:"snapshot,omitempty"`
}

// SizeOut is a measured item.
type SizeOut struct {
	Bytes    uint64 `json:"bytes"`
	Files    uint64 `json:"files"`
	Measured bool   `json:"measured"`
	IsFile   bool   `json:"is_file,omitempty"`
}

// Listener is a listening socket of the host's network namespace.
type Listener struct {
	Proto string `json:"proto"` // tcp | udp
	Addr  string `json:"addr"`
	Port  uint16 `json:"port"`
}

// Iface is a network interface of the host.
type Iface struct {
	Name    string `json:"name"`
	DevType string `json:"devtype,omitempty"` // uevent DEVTYPE (vlan, macvlan, bridge, ...)
}

// HostView is what the probe read of the host's network.
type HostView struct {
	NetOK      bool       `json:"net_ok"` // /host/proc/1/net readable
	Listeners  []Listener `json:"listeners,omitempty"`
	Local      []string   `json:"local,omitempty"` // the host's own addresses
	SysOK      bool       `json:"sys_ok"`          // /host/sys/class/net readable
	Interfaces []Iface    `json:"interfaces,omitempty"`
}

// FSInfo is the filesystem of a host path's nearest existing parent.
type FSInfo struct {
	Dev  uint64 `json:"dev"`
	Free uint64 `json:"free"`
	OK   bool   `json:"ok"`
}

// Answer is one probed address.
type Answer struct {
	IPv4     string `json:"ipv4"`
	Answered bool   `json:"answered"`
	MAC      string `json:"mac,omitempty"`
}

// HelperResult is the helper's last JSON line.
type HelperResult struct {
	MessageType string                      `json:"message_type"`
	Error       string                      `json:"error,omitempty"`
	What        string                      `json:"what,omitempty"`
	ExitCode    int                         `json:"exit_code,omitempty"`
	Sizes       map[string]SizeOut          `json:"sizes,omitempty"`
	View        *HostView                   `json:"view,omitempty"`
	Paths       map[string]restore.PathInfo `json:"paths,omitempty"`
	Statfs      map[string]FSInfo           `json:"statfs,omitempty"`
	Empty       map[string]bool             `json:"empty,omitempty"`
	Answers     []Answer                    `json:"answers,omitempty"`
	Snapshot    string                      `json:"snapshot,omitempty"`
	DataAdded   uint64                      `json:"data_added,omitempty"`
	Bytes       uint64                      `json:"bytes,omitempty"`
	SHA256      string                      `json:"sha256,omitempty"`
	Names       []string                    `json:"names,omitempty"`
	ImageIDs    []string                    `json:"image_ids,omitempty"`
	// ResticErrors are restic's fatal messages (no secrets); logged by the agent only.
	ResticErrors []string `json:"restic_errors,omitempty"`

	RawErr error `json:"-"` // the agent's consumer of the raw stdout failed (pass 2)
}

// HelperMain runs the helper: one request line on stdin (image frames may follow), JSON
// lines on stdout (on stderr for ActionDump), the last one a HelperResult.
func HelperMain(args []string, stdin io.Reader, stdout, stderr io.Writer) int {
	fl := flag.NewFlagSet(HelperCommand, flag.ContinueOnError)
	fl.SetOutput(io.Discard)
	restic := fl.String("restic", restore.ResticBinary, "restic binary")
	tmp := fl.String("tmp", "/tmp", "tmpfs directory")
	hostRoot := fl.String("host", restore.HostRoot, "mount point of the host's root directory")
	if err := fl.Parse(args); err != nil {
		return 2
	}
	br := bufio.NewReaderSize(stdin, 64<<10)
	line, err := readLine(br, maxRequest)
	var req Request
	if err != nil || json.Unmarshal(line, &req) != nil {
		return emit(stdout, &HelperResult{Error: HErrInvalid})
	}
	h := &helper{req: &req, in: br, out: stdout, restic: *restic, tmp: *tmp, hostRoot: *hostRoot}
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()
	if req.Action == ActionDump {
		h.out = stdout
		return emit(stderr, h.dump(ctx))
	}
	return emit(stdout, h.do(ctx))
}

func emit(w io.Writer, r *HelperResult) int {
	r.MessageType = restore.MessageResult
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

type helper struct {
	req      *Request
	in       *bufio.Reader
	out      io.Writer
	restic   string
	tmp      string
	hostRoot string
}

func (h *helper) do(ctx context.Context) *HelperResult {
	switch h.req.Action {
	case ActionProbe:
		return h.probe()
	case ActionARP:
		return h.arp()
	case ActionExport:
		if h.req.Repo == nil || !strings.HasPrefix(h.req.Filename, "/images/") || h.req.Host == "" {
			return &HelperResult{Error: HErrInvalid}
		}
		return h.export(ctx)
	case ActionScan:
		if h.req.Repo == nil || !restore.SnapshotPattern.MatchString(h.req.Snapshot) || !strings.HasPrefix(h.req.Filename, "/images/") {
			return &HelperResult{Error: HErrInvalid}
		}
		return h.scan(ctx)
	}
	return &HelperResult{Error: HErrInvalid}
}

// ---------------------------------------------------------------- probe

func (h *helper) probe() *HelperResult {
	res := &HelperResult{}
	if len(h.req.Sizes) > 0 {
		res.Sizes = map[string]SizeOut{}
		for _, it := range h.req.Sizes {
			if !isAbsClean(it.Path) {
				return &HelperResult{Error: HErrInvalid}
			}
			p := it.Path
			if it.Host {
				info := restore.ResolveHost(h.hostRoot, it.Path)
				if !info.Exists || info.Error {
					res.Sizes[it.Key] = SizeOut{}
					continue
				}
				p = filepath.Join(h.hostRoot, info.Real)
			}
			res.Sizes[it.Key] = measure(p)
		}
	}
	if h.req.HostView {
		v := readHostView(h.hostRoot)
		res.View = &v
	}
	if len(h.req.Paths) > 0 {
		res.Paths = map[string]restore.PathInfo{}
		for _, p := range h.req.Paths {
			if !isAbsClean(p) {
				return &HelperResult{Error: HErrInvalid}
			}
			res.Paths[p] = restore.ResolveHost(h.hostRoot, p)
		}
	}
	if len(h.req.Statfs) > 0 {
		res.Statfs = map[string]FSInfo{}
		for _, p := range h.req.Statfs {
			if !isAbsClean(p) {
				return &HelperResult{Error: HErrInvalid}
			}
			res.Statfs[p] = h.statfs(p)
		}
	}
	if len(h.req.Empty) > 0 {
		res.Empty = map[string]bool{}
		for _, p := range h.req.Empty {
			if !isAbsClean(p) {
				return &HelperResult{Error: HErrInvalid}
			}
			empty, err := dirEmpty(p)
			if err != nil {
				return &HelperResult{Error: HErrInvalid, What: p}
			}
			res.Empty[p] = empty
		}
	}
	return res
}

// walkDir is replaced by the tests.
var walkDir = filepath.WalkDir

// measure sums the apparent sizes (st_size of regular files) and counts the entries below p.
// Symlinks are not followed. The stack may be running: an entry that vanished between the listing
// of its folder and its lstat is skipped; any other unreadable entry makes the item unmeasured.
func measure(p string) SizeOut {
	st, err := os.Lstat(p)
	if err != nil {
		return SizeOut{}
	}
	if !st.IsDir() {
		return SizeOut{Bytes: uint64(max(st.Size(), 0)), Files: 1, Measured: true, IsFile: st.Mode().IsRegular()}
	}
	out := SizeOut{Measured: true}
	err = walkDir(p, func(path string, d fs.DirEntry, err error) error {
		if err != nil {
			if path != p && errors.Is(err, fs.ErrNotExist) {
				return nil
			}
			return err
		}
		if path == p {
			return nil
		}
		if d.Type().IsRegular() {
			info, err := d.Info()
			if errors.Is(err, fs.ErrNotExist) {
				return nil
			}
			if err != nil {
				return err
			}
			out.Bytes += uint64(max(info.Size(), 0))
		}
		out.Files++
		return nil
	})
	if err != nil {
		return SizeOut{}
	}
	return out
}

// statfs reads the free space (f_bavail x f_bsize: the non-root figure) and the device of the
// nearest existing parent of a host path.
func (h *helper) statfs(p string) FSInfo {
	for cur := p; ; cur = filepath.Dir(cur) {
		info := restore.ResolveHost(h.hostRoot, cur)
		if info.Exists && !info.Error {
			full := filepath.Join(h.hostRoot, info.Real)
			var sfs unix.Statfs_t
			var st unix.Stat_t
			if unix.Statfs(full, &sfs) != nil || unix.Stat(full, &st) != nil {
				return FSInfo{}
			}
			return FSInfo{Dev: uint64(st.Dev), Free: sfs.Bavail * uint64(sfs.Bsize), OK: true}
		}
		if cur == "/" {
			return FSInfo{}
		}
	}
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

func isAbsClean(p string) bool { return p != "" && filepath.IsAbs(p) && filepath.Clean(p) == p }

// readHostView reads the host's listeners and addresses from /host/proc/1/net (the network
// namespace of the host's PID 1; /host/proc/net would be the probe's own empty one) and its
// interfaces from /host/sys/class/net, read-only (spikes/phase2 M1, M2).
func readHostView(root string) HostView {
	var v HostView
	netDir := filepath.Join(root, "proc/1/net")
	ok := true
	for _, f := range []struct{ name, proto string }{{"tcp", "tcp"}, {"tcp6", "tcp"}, {"udp", "udp"}, {"udp6", "udp"}} {
		b, err := os.ReadFile(filepath.Join(netDir, f.name))
		if err != nil {
			if f.name == "tcp6" || f.name == "udp6" {
				if errors.Is(err, fs.ErrNotExist) { // IPv6 disabled on the host
					continue
				}
			}
			ok = false
			break
		}
		ls, err := ParseProcNet(b, f.proto)
		if err != nil {
			ok = false
			break
		}
		v.Listeners = append(v.Listeners, ls...)
	}
	if ok {
		b, err := os.ReadFile(filepath.Join(netDir, "fib_trie"))
		if err != nil {
			ok = false
		} else {
			for _, a := range ParseFibTrie(b) {
				v.Local = append(v.Local, a.String())
			}
		}
		if b, err := os.ReadFile(filepath.Join(netDir, "if_inet6")); err == nil {
			for _, a := range ParseIfInet6(b) {
				v.Local = append(v.Local, a.String())
			}
		}
	}
	v.NetOK = ok
	if !ok {
		v.Listeners, v.Local = nil, nil
	}
	sysDir := filepath.Join(root, "sys/class/net")
	if ents, err := os.ReadDir(sysDir); err == nil && len(ents) > 0 {
		v.SysOK = true
		for _, e := range ents {
			ifc := Iface{Name: e.Name()}
			if b, err := os.ReadFile(filepath.Join(sysDir, e.Name(), "uevent")); err == nil {
				for _, l := range strings.Split(string(b), "\n") {
					if t, ok := strings.CutPrefix(l, "DEVTYPE="); ok {
						ifc.DevType = t
					}
				}
			}
			v.Interfaces = append(v.Interfaces, ifc)
		}
	}
	return v
}

// ---------------------------------------------------------------- arp

func (h *helper) arp() *HelperResult {
	var targets []netip.Addr
	for _, s := range h.req.IPv4 {
		a, err := netip.ParseAddr(s)
		if err != nil || !a.Is4() || len(targets) >= maxAddresses {
			return &HelperResult{Error: HErrInvalid}
		}
		targets = append(targets, a)
	}
	tries := h.req.Tries
	if tries <= 0 || tries > 5 {
		tries = 2
	}
	got, err := probeARP(targets, tries, time.Second, 2*time.Second)
	if err != nil {
		return &HelperResult{Error: HErrARP, What: err.Error()}
	}
	res := &HelperResult{}
	for _, t := range targets {
		a := Answer{IPv4: t.String()}
		if mac, ok := got[t]; ok {
			a.Answered, a.MAC = true, mac
		}
		res.Answers = append(res.Answers, a)
	}
	return res
}

// ---------------------------------------------------------------- restic

func (h *helper) resticEnv(lock bool) ([]string, []string, error) {
	dir := filepath.Join(h.tmp, "fw")
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, nil, err
	}
	clientPEM, caPEM := filepath.Join(dir, "client.pem"), filepath.Join(dir, "ca.pem")
	if err := os.WriteFile(clientPEM, []byte(h.req.Repo.ClientPEM), 0o600); err != nil {
		return nil, nil, err
	}
	if err := os.WriteFile(caPEM, []byte(h.req.Repo.CAPEM), 0o600); err != nil {
		return nil, nil, err
	}
	env := []string{"PATH=/usr/local/bin:/usr/bin:/bin", "HOME=" + h.tmp, "TMPDIR=" + h.tmp,
		"RESTIC_PASSWORD=" + h.req.Repo.Password, "RESTIC_PROGRESS_FPS=0.2"}
	args := []string{"-r", h.req.Repo.URL, "--no-cache", "--json"}
	if !lock {
		args = append(args, "--no-lock")
	}
	if h.req.Repo.CAPEM != "" {
		args = append(args, "--cacert", caPEM)
	}
	if h.req.Repo.ClientPEM != "" {
		args = append(args, "--tls-client-cert", clientPEM)
	}
	return env, args, nil
}

// resticErrors collects restic's exit_error messages from its stderr.
func resticErrors(r io.Reader, errs *[]string, mu *sync.Mutex) {
	sc := bufio.NewScanner(r)
	sc.Buffer(make([]byte, 64<<10), 1<<20)
	for sc.Scan() {
		var m struct {
			MessageType string `json:"message_type"`
			Message     string `json:"message"`
		}
		if json.Unmarshal(sc.Bytes(), &m) == nil && m.MessageType == "exit_error" {
			mu.Lock()
			if len(*errs) < 20 {
				msg := m.Message
				if i := strings.IndexByte(msg, '\n'); i >= 0 {
					msg = msg[:i]
				}
				*errs = append(*errs, msg)
			}
			mu.Unlock()
		}
	}
	_, _ = io.Copy(io.Discard, r)
}

func exitCode(err error) int {
	if err == nil {
		return 0
	}
	var ee *exec.ExitError
	if errors.As(err, &ee) {
		if c := ee.ExitCode(); c >= 0 {
			return c
		}
		return 128 + int(syscall.SIGKILL)
	}
	return -1
}

func resticFailure(code int, errs []string) *HelperResult {
	r := &HelperResult{Error: HErrRestic, What: fmt.Sprintf("restic_exit_%d", code), ExitCode: code, ResticErrors: errs}
	switch code {
	case 10:
		r.Error, r.What = HErrRepository, "repository_missing"
	case 12:
		r.Error, r.What = HErrRepository, "wrong_password"
	}
	for _, m := range errs {
		if strings.Contains(m, "not found") || strings.Contains(m, "no matching ID") {
			r.Error, r.What = HErrNotFound, "snapshot"
		}
	}
	return r
}

// export runs "restic backup --stdin-from-command" with image-relay reading the FIFO that
// this helper fills with the frames of its stdin.
func (h *helper) export(ctx context.Context) *HelperResult {
	env, global, err := h.resticEnv(true)
	if err != nil {
		return &HelperResult{Error: HErrTmpfs}
	}
	self, err := os.Executable()
	if err != nil {
		return &HelperResult{Error: HErrInvalid, What: "self"}
	}
	fifo := filepath.Join(h.tmp, filepath.Base(exportFIFO))
	_ = os.Remove(fifo)
	_ = os.Remove(fifo + relayCut)
	if err := unix.Mkfifo(fifo, 0o600); err != nil {
		return &HelperResult{Error: HErrTmpfs, What: "fifo"}
	}
	defer os.Remove(fifo)
	feedDone := make(chan error, 1)
	go func() {
		f, err := os.OpenFile(fifo, os.O_WRONLY, 0)
		if err != nil {
			feedDone <- err
			return
		}
		_, err = io.Copy(f, h.in)
		_ = f.Close()
		feedDone <- err
	}()
	args := append(slices.Clone(global), "backup", "--stdin-from-command", "--stdin-filename", h.req.Filename,
		"--host", h.req.Host)
	if len(h.req.Tags) > 0 {
		args = append(args, "--tag", strings.Join(h.req.Tags, ","))
	}
	args = append(args, "--", self, RelayCommand, fifo)
	cmd := exec.Command(h.restic, args...)
	cmd.Env, cmd.Dir = env, "/"
	stdout, err := cmd.StdoutPipe()
	if err != nil {
		return &HelperResult{Error: HErrRestic, What: "start"}
	}
	stderr, err := cmd.StderrPipe()
	if err != nil {
		return &HelperResult{Error: HErrRestic, What: "start"}
	}
	if err := cmd.Start(); err != nil {
		return &HelperResult{Error: HErrRestic, What: "start"}
	}
	stopWatch := context.AfterFunc(ctx, func() { _ = cmd.Process.Signal(syscall.SIGINT) })
	defer stopWatch()
	var errs []string
	var mu sync.Mutex
	var wg sync.WaitGroup
	wg.Add(1)
	go func() { defer wg.Done(); resticErrors(stderr, &errs, &mu) }()
	var summary struct {
		MessageType string `json:"message_type"`
		SnapshotID  string `json:"snapshot_id"`
		DataAdded   uint64 `json:"data_added"`
	}
	sc := bufio.NewScanner(stdout)
	sc.Buffer(make([]byte, 64<<10), 1<<20)
	for sc.Scan() {
		var m struct {
			MessageType string `json:"message_type"`
		}
		if json.Unmarshal(sc.Bytes(), &m) == nil && m.MessageType == "summary" {
			_ = json.Unmarshal(sc.Bytes(), &summary)
		}
	}
	_, _ = io.Copy(io.Discard, stdout)
	wg.Wait()
	code := exitCode(cmd.Wait())
	// restic may end before opening the FIFO (a repository error): unblock the feeder.
	if rf, err := os.OpenFile(fifo, os.O_RDONLY|unix.O_NONBLOCK, 0); err == nil {
		_ = rf.Close()
	}
	select {
	case <-feedDone:
	case <-time.After(5 * time.Second):
	}
	if ctx.Err() != nil {
		return &HelperResult{Error: HErrRestic, What: "interrupted", ExitCode: code}
	}
	if code != 0 || summary.SnapshotID == "" {
		r := resticFailure(code, errs)
		if _, err := os.Lstat(fifo + relayCut); err == nil && r.Error == HErrRestic {
			// The relay refused the stream (cut, or not matching its trailer): no snapshot. Any
			// other end is restic's own (repository, space for its packs).
			r.Error = HErrStream
		}
		return r
	}
	return &HelperResult{Snapshot: summary.SnapshotID, DataAdded: summary.DataAdded}
}

// dumpCmd starts "restic dump <snapshot> <file>" with its stdout given.
func (h *helper) dumpCmd(ctx context.Context, stdout io.Writer) (func() (int, []string), error) {
	env, global, err := h.resticEnv(false)
	if err != nil {
		return nil, err
	}
	cmd := exec.Command(h.restic, append(slices.Clone(global), "dump", h.req.Snapshot, h.req.Filename)...)
	cmd.Env, cmd.Dir, cmd.Stdout = env, "/", stdout
	stderr, err := cmd.StderrPipe()
	if err != nil {
		return nil, err
	}
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	stopWatch := context.AfterFunc(ctx, func() { _ = cmd.Process.Signal(syscall.SIGINT) })
	var errs []string
	var mu sync.Mutex
	var wg sync.WaitGroup
	wg.Add(1)
	go func() { defer wg.Done(); resticErrors(stderr, &errs, &mu) }()
	return func() (int, []string) {
		wg.Wait()
		code := exitCode(cmd.Wait())
		stopWatch()
		return code, errs
	}, nil
}

// scan reads the tar from the repository: its size, sha256 and the names a load applies.
func (h *helper) scan(ctx context.Context) *HelperResult {
	pr, pw := io.Pipe()
	wait, err := h.dumpCmd(ctx, pw)
	if err != nil {
		return &HelperResult{Error: HErrRestic, What: "start"}
	}
	scanDone := make(chan struct{})
	var ts TarScan
	var scanErr error
	go func() {
		defer close(scanDone)
		ts, scanErr = ScanImageTar(pr)
		_, _ = io.Copy(io.Discard, pr)
	}()
	code, errs := wait()
	_ = pw.Close()
	<-scanDone
	if ctx.Err() != nil {
		return &HelperResult{Error: HErrRestic, What: "interrupted"}
	}
	if code != 0 {
		return resticFailure(code, errs)
	}
	if scanErr != nil {
		return &HelperResult{Error: HErrTar, Bytes: ts.Bytes, SHA256: ts.SHA256}
	}
	return &HelperResult{Bytes: ts.Bytes, SHA256: ts.SHA256, Names: ts.Names, ImageIDs: ts.ImageIDs}
}

// dump writes the tar to stdout (the agent streams it into the Engine's load).
func (h *helper) dump(ctx context.Context) *HelperResult {
	if h.req.Repo == nil || !restore.SnapshotPattern.MatchString(h.req.Snapshot) || !strings.HasPrefix(h.req.Filename, "/images/") {
		return &HelperResult{Error: HErrInvalid}
	}
	bw := bufio.NewWriterSize(h.out, 256<<10)
	wait, err := h.dumpCmd(ctx, bw)
	if err != nil {
		return &HelperResult{Error: HErrRestic, What: "start"}
	}
	code, errs := wait()
	if err := bw.Flush(); err != nil && code == 0 {
		return &HelperResult{Error: HErrStream}
	}
	if code != 0 {
		return resticFailure(code, errs)
	}
	return &HelperResult{}
}
