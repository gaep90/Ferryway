package backup

import (
	"context"
	"errors"
	"fmt"
	"net/url"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/mount"

	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// Defaults and bounds of the per-stack settings (specification; design "Timeouts").
const (
	DefaultDowntimeLimit    = 30 * time.Minute
	DefaultHealthTimeout    = 5 * time.Minute
	DefaultUnreachableGrace = 5 * time.Minute
	maxSettingSeconds       = 7 * 24 * 3600
	maxPasswordLen          = 1024
	maxNames                = 1000
)

// Paths inside the service container (B3): the backup root is /data.
const (
	DataRoot    = "/data"
	VolumesRoot = "/data/volumes/"
	BindsRoot   = "/data/binds"
)

var (
	stackKeyPattern = regexp.MustCompile(`^(compose|container):[a-zA-Z0-9][a-zA-Z0-9_.-]{0,254}$`)
	uuidPattern     = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
	volumePattern   = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,254}$`)
	snapshotPattern = regexp.MustCompile(`^[0-9a-f]{64}$`)
	repoPathPattern = regexp.MustCompile(`^repo/([0-9a-f-]{36})/([0-9a-f-]{36})/?$`)
)

// InvalidError rejects an operation as INVALID: the parameters are malformed
// or name something that is not in the stack.
type InvalidError struct{ Reason string }

func (e *InvalidError) Error() string { return e.Reason }

func invalid(format string, a ...any) error { return &InvalidError{Reason: fmt.Sprintf(format, a...)} }

// ErrStackChanged means the containers of the stack differ from the central's
// list: the operation is accepted and fails with STACK_CHANGED, and the central
// refreshes the inventory before the next attempt.
var ErrStackChanged = errors.New("the containers of the stack changed since the last inventory")

// Settings are the validated timings of one run.
type Settings struct {
	DowntimeLimit    time.Duration
	HealthTimeout    time.Duration
	UnreachableGrace time.Duration
	HotLimit         time.Duration // 0 = no first pass
}

func seconds(v uint32, def time.Duration) time.Duration {
	if v == 0 {
		return def
	}
	return time.Duration(v) * time.Second
}

// ValidateShape checks the parameters without Docker: the format of every
// name, the repository URL against the central's agent endpoint, the bounds.
func ValidateShape(p *agentv1.BackupParams, repoBase *url.URL) (Settings, error) {
	var s Settings
	if p == nil {
		return s, invalid("backup parameters missing")
	}
	if !stackKeyPattern.MatchString(p.GetStackKey()) {
		return s, invalid("invalid stack key")
	}
	if !uuidPattern.MatchString(p.GetStackId()) {
		return s, invalid("invalid stack id")
	}
	if len(p.GetVolumes())+len(p.GetBinds()) == 0 {
		return s, invalid("nothing to copy: no volume and no bind")
	}
	if len(p.GetVolumes()) > maxNames || len(p.GetBinds()) > maxNames || len(p.GetContainers()) > maxNames {
		return s, invalid("too many names")
	}
	seen := map[string]bool{}
	for _, v := range p.GetVolumes() {
		if !volumePattern.MatchString(v) || seen["v:"+v] {
			return s, invalid("invalid or repeated volume name")
		}
		seen["v:"+v] = true
	}
	for _, b := range p.GetBinds() {
		if len(b) > 4096 || !filepath.IsAbs(b) || filepath.Clean(b) != b || b == "/" || strings.ContainsRune(b, 0) || seen["b:"+b] {
			return s, invalid("invalid or repeated bind path")
		}
		seen["b:"+b] = true
	}
	if len(p.GetContainers()) == 0 {
		return s, invalid("container list missing")
	}
	for _, c := range p.GetContainers() {
		if c == "" || len(c) > 255 || strings.ContainsAny(c, "/\x00") {
			return s, invalid("invalid container name")
		}
	}
	if err := checkRepositoryURL(p.GetRepositoryUrl(), repoBase); err != nil {
		return s, err
	}
	if pw := p.GetRepositoryPassword(); pw == "" || len(pw) > maxPasswordLen || strings.ContainsAny(pw, "\x00\n") {
		return s, invalid("invalid repository password")
	}
	if ps := p.GetParentSnapshotId(); ps != "" && !snapshotPattern.MatchString(ps) {
		return s, invalid("invalid parent snapshot id")
	}
	for _, v := range []uint32{p.GetDowntimeLimitS(), p.GetHealthTimeoutS(), p.GetRepositoryUnreachableGraceS(), p.GetHotLimitS()} {
		if v > maxSettingSeconds {
			return s, invalid("setting out of range")
		}
	}
	s.DowntimeLimit = seconds(p.GetDowntimeLimitS(), DefaultDowntimeLimit)
	s.HealthTimeout = seconds(p.GetHealthTimeoutS(), DefaultHealthTimeout)
	s.HotLimit = seconds(p.GetHotLimitS(), 0)
	s.UnreachableGrace = seconds(p.GetRepositoryUnreachableGraceS(), DefaultUnreachableGrace)
	return s, nil
}

// checkRepositoryURL accepts only <base>/repo/<uuid>/<uuid>/ on the central's
// own agent endpoint: the node never talks to another host. A path in the base
// URL (a central behind a path prefix) must be the exact start of the path.
func checkRepositoryURL(raw string, base *url.URL) error {
	if base == nil {
		return invalid("no repository endpoint configured")
	}
	u, err := url.Parse(raw)
	if err != nil || u.User != nil || u.RawQuery != "" || u.Fragment != "" || u.Opaque != "" {
		return invalid("invalid repository URL")
	}
	if u.Scheme != base.Scheme || !strings.EqualFold(u.Hostname(), base.Hostname()) || port(u) != port(base) {
		return invalid("repository URL is not on the central's agent endpoint")
	}
	prefix := strings.TrimSuffix(base.EscapedPath(), "/") + "/"
	rest, ok := strings.CutPrefix(u.EscapedPath(), prefix)
	if !ok {
		return invalid("invalid repository path")
	}
	m := repoPathPattern.FindStringSubmatch(rest)
	if m == nil || !uuidPattern.MatchString(m[1]) || !uuidPattern.MatchString(m[2]) {
		return invalid("invalid repository path")
	}
	return nil
}

func port(u *url.URL) string {
	if p := u.Port(); p != "" {
		return p
	}
	if u.Scheme == "https" {
		return "443"
	}
	return "80"
}

// ResticRepository returns the restic repository argument for a checked URL.
func ResticRepository(raw string) string {
	if !strings.HasSuffix(raw, "/") {
		raw += "/"
	}
	return "rest:" + raw
}

// Plan is the validated work on one stack.
type Plan struct {
	Stack   *inventory.Stack
	Members []Member
	Order   Order
	Mounts  []Mount
	// Policies maps container id to its restart policy (journal only).
	Policies map[string]string
}

// BuildPlan checks the parameters against the live Docker state and computes
// the mounts and the order. Errors: *InvalidError or ErrStackChanged.
func BuildPlan(scan *inventory.Scan, p *agentv1.BackupParams, dockerRoot string) (*Plan, error) {
	st := scan.Stack(p.GetStackKey())
	if st == nil {
		return nil, invalid("stack not in the inventory")
	}
	live := make([]string, 0, len(st.Containers))
	for _, c := range st.Containers {
		live = append(live, c.Name)
	}
	want := slices.Clone(p.GetContainers())
	slices.Sort(want)
	slices.Sort(live)
	if !slices.Equal(want, live) {
		return nil, ErrStackChanged
	}
	vols := map[string]bool{}
	binds := map[string]bool{}
	for _, c := range st.Containers {
		for _, m := range c.Inspect.Mounts {
			switch m.Type {
			case mount.TypeVolume:
				vols[m.Name] = true
			case mount.TypeBind:
				binds[filepath.Clean(m.Source)] = true
			}
		}
	}
	plan := &Plan{Stack: st, Policies: map[string]string{}}
	for _, v := range slices.Sorted(slices.Values(p.GetVolumes())) {
		if !vols[v] {
			return nil, invalid("volume %q is not mounted by a container of the stack", v)
		}
		plan.Mounts = append(plan.Mounts, Mount{Volume: true, Source: v, Target: VolumesRoot + v})
	}
	for _, b := range slices.Sorted(slices.Values(p.GetBinds())) {
		if !binds[b] {
			return nil, invalid("bind path is not a bind source of the stack")
		}
		if sys, _ := inventory.SystemPath(b, dockerRoot); sys {
			return nil, invalid("bind path is on the system list")
		}
		if holdsDockerData(b, dockerRoot) {
			return nil, invalid("bind path contains the data directory of Docker")
		}
		plan.Mounts = append(plan.Mounts, Mount{Source: b, Target: BindsRoot + b})
	}
	for _, c := range st.Containers {
		m := Member{ID: c.Inspect.ID, Name: c.Name}
		if c.Compose != nil {
			m.Service = c.Compose.GetService()
			for _, d := range c.Compose.GetDependsOn() {
				m.DependsOn = append(m.DependsOn, Dependency{Service: d.GetService(), Condition: d.GetCondition()})
			}
		}
		if s := c.Inspect.State; s != nil {
			m.Running = s.Running
			if t, err := time.Parse(time.RFC3339Nano, s.StartedAt); err == nil {
				m.StartedAt = t
			}
		}
		if hc := c.Inspect.HostConfig; hc != nil {
			if nm := string(hc.NetworkMode); strings.HasPrefix(nm, "container:") {
				m.NetworkTarget = strings.TrimPrefix(nm, "container:")
			}
			plan.Policies[m.ID] = string(hc.RestartPolicy.Name)
		}
		plan.Members = append(plan.Members, m)
	}
	plan.Order = ComputeOrder(plan.Members)
	return plan, nil
}

// SnapshotPathName maps a path inside the snapshot back to what the user knows:
// "/data/volumes/<name>/x" stays as is (the central maps it with the manifest),
// anything outside /data is dropped. Used for unreadable-file reports.
func SnapshotPathName(p string) (string, bool) {
	if p == DataRoot || strings.HasPrefix(p, DataRoot+"/") {
		return p, true
	}
	return "", false
}

// holdsDockerData reports whether host path p contains the data directory of
// Docker: copying it would take in every other stack's volumes. (p itself
// being it, or below it, is on the system list already.) containerd's data
// directory is an ordinary folder for a backup (owner decision of 11 Dec): a
// bind on it, below it or above it is copied like any other.
func holdsDockerData(p, dockerRoot string) bool {
	p = filepath.Clean(p)
	root := inventory.DefaultDockerRootDir
	if dockerRoot != "" {
		root = filepath.Clean(dockerRoot)
	}
	return p == "/" || root == p || strings.HasPrefix(root, p+"/")
}

// VolumeInfo is what the backup reads from a volume inspect. Driver options
// are never kept: a CIFS password is readable there (stage 4 K4).
type VolumeInfo struct {
	Kind   agentv1.VolumeKind
	Device string // Options.device, bind-backed volumes only
}

// CheckVolumes inspects every volume of the plan: only local volumes are
// copied. NFS, CIFS and plugin volumes are not (specification: a network
// volume is saved as how to recreate it), and a bind-backed volume is copied
// only when its directory passes the same test as a bind. Errors:
// *InvalidError, ErrStackChanged (volume gone) or a Docker error.
func CheckVolumes(ctx context.Context, eng Engine, plan *Plan, dockerRoot string) error {
	for _, m := range plan.Mounts {
		if !m.Volume {
			continue
		}
		vi, err := eng.VolumeInfo(ctx, m.Source)
		if cerrdefs.IsNotFound(err) {
			return ErrStackChanged
		}
		if err != nil {
			return err
		}
		switch vi.Kind {
		case agentv1.VolumeKind_VOLUME_KIND_LOCAL:
		case agentv1.VolumeKind_VOLUME_KIND_BIND_BACKED:
			dev := filepath.Clean(vi.Device)
			if !filepath.IsAbs(dev) {
				return invalid("volume %q is bind-backed with no absolute directory", m.Source)
			}
			if sys, _ := inventory.SystemPath(dev, dockerRoot); sys || holdsDockerData(dev, dockerRoot) {
				return invalid("volume %q is backed by a system path", m.Source)
			}
		default:
			return invalid("volume %q is a network or plugin volume: it is not copied", m.Source)
		}
	}
	return nil
}
