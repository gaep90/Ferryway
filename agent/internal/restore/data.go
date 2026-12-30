package restore

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/api/types/volume"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// Paths of the data snapshot (stage 6 design, service container): volumes under
// /data/volumes/<volume name>, bind folders under /data/binds<absolute host path>.
const (
	snapVolumes = "/data/volumes/"
	snapBinds   = "/data/binds"
	targetMount = "/restore/target"
	probeMount  = "/probe/"
)

// Capabilities of the restore service container (spikes/stage10 R1): CHOWN, FOWNER and
// FSETID keep owners, modes and setgid bits; DAC_OVERRIDE lets restic rewrite files in
// directories it does not own; MKNOD for device nodes (not covered by R1), named volumes
// only. A host directory (bind folder, device of a bind-backed volume) gets no MKNOD, and
// its source is refused before anything is written when it holds a device node or a
// setuid/setgid file (stage 10 design, point 29): the copy was written by a node, and
// such entries on the host would turn one compromised node into root on another.
var (
	restoreCaps     = []string{"CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID", "MKNOD"}
	restoreHostCaps = []string{"CHOWN", "DAC_OVERRIDE", "FOWNER", "FSETID"}
)

// dataParams returns the parameters of restore.data or restore.data.check (the check runs
// the same checks and writes nothing).
func dataParams(op *agentv1.Operation) *agentv1.RestoreDataParams {
	if op.GetType() == TypeDataCheck {
		return op.GetRestoreDataCheck()
	}
	return op.GetRestoreData()
}

func validateData(op *agentv1.Operation) error {
	p := dataParams(op)
	if p == nil {
		return invalid("%s parameters missing", op.GetType())
	}
	if err := validRepository(p.GetRepository()); err != nil {
		return err
	}
	if !snapshotPattern.MatchString(p.GetSnapshotId()) {
		return invalid("invalid snapshot id")
	}
	if k := p.GetStackKey(); k != "" && !stackKeyPattern.MatchString(k) {
		return invalid("invalid stack key")
	}
	if len(p.GetItems()) == 0 || len(p.GetItems()) > maxItems {
		return invalid("items missing")
	}
	var volumes, binds []string
	for _, it := range p.GetItems() {
		switch it.GetKind() {
		case agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME:
			if !objectNamePattern.MatchString(it.GetSource()) || !objectNamePattern.MatchString(it.GetTarget()) {
				return invalid("invalid volume name")
			}
			if slices.Contains(volumes, it.GetTarget()) {
				return invalid("volume given twice")
			}
			if strings.HasPrefix(it.GetTarget(), testVolumePrefix) {
				return invalid("reserved volume name")
			}
			volumes = append(volumes, it.GetTarget())
		case agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND_TO_VOLUME:
			// Mode 2: a bind folder of the copy into a new volume (never its host path).
			s := it.GetSource()
			if !isAbsClean(s) || s == "/" || strings.ContainsAny(s, ":,\x00") || !objectNamePattern.MatchString(it.GetTarget()) {
				return invalid("invalid bind path or volume name")
			}
			if slices.Contains(volumes, it.GetTarget()) {
				return invalid("volume given twice")
			}
			if strings.HasPrefix(it.GetTarget(), testVolumePrefix) {
				return invalid("reserved volume name")
			}
			volumes = append(volumes, it.GetTarget())
		case agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND:
			s := it.GetSource()
			if !isAbsClean(s) || s == "/" || strings.ContainsAny(s, ":,\x00") || (it.GetTarget() != "" && it.GetTarget() != s) {
				return invalid("invalid bind path")
			}
			if slices.ContainsFunc(binds, func(b string) bool { return within(s, b) || within(b, s) }) {
				return invalid("bind paths overlap")
			}
			binds = append(binds, s)
		default:
			return invalid("invalid item kind")
		}
	}
	return nil
}

func dataTimeout(op *agentv1.Operation) time.Duration {
	return bounded(dataParams(op).GetTimeoutS(), maxDataTimeout, maxDataTimeout)
}

// inspected is one container of the node, Ferryway's own included.
type inspected struct {
	name     string
	ferryway bool
	running  bool
	mounts   []container.MountPoint
}

func (e *Executor) allContainers(ctx context.Context) ([]inspected, error) {
	list, err := e.API.ContainerList(ctx, client.ContainerListOptions{All: true})
	if err != nil {
		return nil, err
	}
	var out []inspected
	for _, it := range list.Items {
		c, err := e.API.ContainerInspect(ctx, it.ID, client.ContainerInspectOptions{})
		if cerrdefs.IsNotFound(err) {
			continue
		}
		if err != nil {
			return nil, err
		}
		in := inspected{name: strings.TrimPrefix(c.Container.Name, "/"), mounts: c.Container.Mounts}
		if c.Container.Config != nil {
			_, in.ferryway = c.Container.Config.Labels[inventory.LabelFerryway]
		}
		if s := c.Container.State; s != nil {
			in.running = s.Running || s.Restarting || s.Paused
		}
		out = append(out, in)
	}
	return out, nil
}

// checkUsers applies the specification's rules to the containers using a target: none
// may be running, and none may be outside the stack. In a check (restore.data.check), a
// running container of the stack is reported (it will be stopped first), not refused.
func checkUsers(users []inspected, stack map[string]bool, what string, check bool, res *agentv1.RestoreItemResult) error {
	for _, u := range users {
		if u.running && check && stack[u.name] {
			res.InUseByStack = true
			continue
		}
		if u.running {
			return fail(agentv1.RestoreFailure_RESTORE_FAILURE_IN_USE, what+" used by "+u.name)
		}
	}
	for _, u := range users {
		if !u.ferryway && !stack[u.name] {
			return fail(agentv1.RestoreFailure_RESTORE_FAILURE_USED_OUTSIDE_STACK, what+" used by "+u.name)
		}
	}
	return nil
}

// dataTarget is one checked item.
type dataTarget struct {
	item   *agentv1.RestoreDataItem
	res    *agentv1.RestoreItemResult
	mount  *mount.Mount // volume target
	bind   string       // bind target (host path)
	host   string       // host directory written: the bind, or the device of a bind-backed volume
	source string       // path in the snapshot
	probe  string       // mount point of a volume target in the probe
	// missing: a volume target that does not exist yet (restore.data.check only).
	missing bool
}

func (t *dataTarget) attach(at string, readOnly bool) ([]mount.Mount, []string) {
	if t.mount != nil {
		m := *t.mount
		m.Target, m.ReadOnly = at, readOnly
		return []mount.Mount{m}, nil
	}
	b := t.bind + ":" + at
	if readOnly {
		b += ":ro"
	}
	return nil, []string{b}
}

func (t *dataTarget) name() string {
	if t.mount != nil {
		return "volume " + t.mount.Source
	}
	return "bind " + t.bind
}

// volumeCache inspects each volume once.
type volumeCache struct {
	e    *Executor
	seen map[string]*volume.Volume
}

func (c *volumeCache) get(ctx context.Context, name string) (*volume.Volume, error) {
	if v, ok := c.seen[name]; ok {
		return v, nil
	}
	if c.seen == nil {
		c.seen = map[string]*volume.Volume{}
	}
	r, err := c.e.API.VolumeInspect(ctx, name, client.VolumeInspectOptions{})
	if cerrdefs.IsNotFound(err) {
		c.seen[name] = nil
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	v := r.Volume
	c.seen[name] = &v
	return &v, nil
}

// device returns the host directory of a bind-backed volume ("" otherwise).
func (c *volumeCache) device(ctx context.Context, name string) (string, error) {
	v, err := c.get(ctx, name)
	if err != nil || v == nil {
		return "", err
	}
	return bindDevice(v.Driver, v.Options), nil
}

// hostSources returns the host directories a container mount reaches: the bind source,
// or the device of a bind-backed volume.
func hostSources(ctx context.Context, vc *volumeCache, c inspected) ([]string, error) {
	var out []string
	for _, m := range c.mounts {
		switch m.Type {
		case mount.TypeBind:
			out = append(out, m.Source)
		case mount.TypeVolume:
			dev, err := vc.device(ctx, m.Name)
			if err != nil {
				return nil, err
			}
			if dev != "" {
				out = append(out, dev)
			}
		}
	}
	return out, nil
}

func overlap(a, b string) bool { return within(a, b) || within(b, a) }

// tiedToStack reports whether a volume target belongs to the stack (specification: the
// names come from the stack's inventory): the copy's own name, a volume of the stack's
// Compose project (labels survive a Portainer stop, which removes the containers), or a
// volume a container of the stack mounts.
func tiedToStack(it *agentv1.RestoreDataItem, v *volume.Volume, project string, stack map[string]bool, all []inspected) bool {
	if it.GetTarget() == it.GetSource() || project != "" && v.Labels[inventory.LabelProject] == project {
		return true
	}
	return slices.ContainsFunc(all, func(c inspected) bool {
		return stack[c.name] && slices.ContainsFunc(c.mounts, func(m container.MountPoint) bool {
			return m.Type == mount.TypeVolume && m.Name == it.GetTarget()
		})
	})
}

func runData(ctx context.Context, e *Executor, r *run, op *agentv1.Operation) (*agentv1.OperationResult, error) {
	p := dataParams(op)
	check := op.GetType() == TypeDataCheck
	res := &agentv1.RestoreDataResult{}
	out := &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_RestoreData{RestoreData: res}}
	if check {
		out.TypedResult = &agentv1.OperationResult_RestoreDataCheck{RestoreDataCheck: res}
	}
	r.progress("check", -1)

	scan, err := e.Scanner.Scan(ctx)
	if err != nil {
		return out, err
	}
	if scan.Own == nil {
		return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_OWN_CONTAINER, "")
	}
	stack := map[string]bool{}
	project := ""
	if k := p.GetStackKey(); k != "" {
		project, _ = strings.CutPrefix(k, "compose:")
		if project == k {
			project = ""
		}
		st := scan.Stack(k)
		// A Compose stack stopped through Portainer has no container left (spikes/stage0
		// C5): its volumes keep the project label.
		if st == nil && project == "" {
			return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_STACK_UNKNOWN, k)
		}
		if st != nil {
			for _, c := range st.Containers {
				stack[c.Name] = true
			}
		}
	}
	root := e.dockerRoot(ctx)
	all, err := e.allContainers(ctx)
	if err != nil {
		return out, err
	}
	vc := &volumeCache{e: e}

	// 1. Check every item against the live state before anything runs (lexical paths).
	var targets []*dataTarget
	for _, it := range p.GetItems() {
		t := &dataTarget{item: it, res: &agentv1.RestoreItemResult{Kind: it.GetKind(), Source: it.GetSource(), Target: it.GetTarget()}}
		res.Items = append(res.Items, t.res)
		targets = append(targets, t)
		var users []inspected
		switch it.GetKind() {
		case agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME, agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND_TO_VOLUME:
			t.source = snapVolumes + it.GetSource()
			if it.GetKind() == agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND_TO_VOLUME {
				t.source = snapBinds + it.GetSource()
			}
			v, err := vc.get(ctx, it.GetTarget())
			if err != nil {
				return out, err
			}
			if v == nil && check {
				// A volume created by the restore before the write: reported, checked as new.
				t.res.Failure = agentv1.RestoreFailure_RESTORE_FAILURE_VOLUME_MISSING
				t.res.WasEmpty, t.missing = true, true
				continue
			}
			if v == nil {
				return out, t.failed(agentv1.RestoreFailure_RESTORE_FAILURE_VOLUME_MISSING, it.GetTarget())
			}
			switch inventory.VolumeKind(v.Driver, v.Options) {
			case agentv1.VolumeKind_VOLUME_KIND_LOCAL, agentv1.VolumeKind_VOLUME_KIND_BIND_BACKED:
			default: // NFS, CIFS, plugins: recreated only, never written (stage 4 design)
				return out, t.failed(agentv1.RestoreFailure_RESTORE_FAILURE_VOLUME_NOT_LOCAL, it.GetTarget())
			}
			if dev := bindDevice(v.Driver, v.Options); dev != "" {
				if err := hostPathOK(dev, root); err != nil {
					return out, t.failedErr(err)
				}
				t.host = dev
			}
			if p.GetStackKey() != "" && !tiedToStack(it, v, project, stack, all) {
				return out, t.failed(agentv1.RestoreFailure_RESTORE_FAILURE_TARGET_OUTSIDE_STACK, "volume "+it.GetTarget())
			}
			t.mount = &mount.Mount{Type: mount.TypeVolume, Source: it.GetTarget()}
			for _, c := range all {
				if slices.ContainsFunc(c.mounts, func(m container.MountPoint) bool {
					return m.Type == mount.TypeVolume && m.Name == it.GetTarget()
				}) {
					users = append(users, c)
				}
			}
		case agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND:
			t.source = snapBinds + it.GetSource()
			t.bind, t.host = it.GetSource(), it.GetSource()
			t.res.Target = it.GetSource()
			if err := hostPathOK(t.bind, root); err != nil {
				return out, t.failedErr(err)
			}
		}
		if t.host != "" {
			for _, c := range all {
				srcs, err := hostSources(ctx, vc, c)
				if err != nil {
					return out, err
				}
				if slices.ContainsFunc(srcs, func(s string) bool { return overlap(s, t.host) }) && !slices.ContainsFunc(users, func(u inspected) bool { return u.name == c.name }) {
					users = append(users, c)
				}
			}
		}
		if err := checkUsers(users, stack, t.name(), check, t.res); err != nil {
			return out, t.failedErr(err)
		}
	}

	// 2. Probe (read-only, no network, no secret, nothing created): the host's root to
	// resolve every host path (targets and the sources of every container's mounts), and
	// the volume targets to see if they are empty.
	probe := &HelperRequest{Action: ActionProbe}
	spec := &svcSpec{opID: r.id, caps: []string{"DAC_READ_SEARCH"}, req: probe, timeout: 2 * time.Minute,
		mounts: []mount.Mount{hostRootMount()}}
	var paths []string
	for i, t := range targets {
		if t.missing {
			continue
		}
		if t.mount != nil {
			t.probe = fmt.Sprintf("%s%d", probeMount, i)
			m, _ := t.attach(t.probe, true)
			spec.mounts = append(spec.mounts, m...)
			probe.Probe = append(probe.Probe, t.probe)
		}
		if t.host != "" {
			paths = appendUnique(paths, t.host)
		}
	}
	srcsOf := map[string][]string{}
	for _, c := range all {
		srcs, err := hostSources(ctx, vc, c)
		if err != nil {
			return out, err
		}
		srcsOf[c.name] = srcs
		for _, s := range srcs {
			if isAbsClean(s) {
				paths = appendUnique(paths, s)
			}
		}
	}
	slices.Sort(paths)
	probe.Paths = paths
	pr, err := e.runHelper(ctx, scan.Own, spec)
	if err != nil {
		return out, err
	}
	if pr.Error != "" {
		return out, helperFailure(pr)
	}
	real := func(p string) string {
		if info, ok := pr.Paths[p]; ok && info.Real != "" {
			return info.Real
		}
		return p
	}

	// 3. Real paths: no symlink in a target, the rules again, users by real path.
	for _, t := range targets {
		if t.missing {
			continue
		}
		if t.host != "" {
			info, ok := pr.Paths[t.host]
			if !ok || info.Symlink || info.Error || info.Exists && !info.Dir {
				return out, t.failed(agentv1.RestoreFailure_RESTORE_FAILURE_UNSUPPORTED_PATH, t.host)
			}
			var users []inspected
			for _, c := range all {
				if slices.ContainsFunc(srcsOf[c.name], func(s string) bool { return overlap(real(s), t.host) }) {
					users = append(users, c)
				}
			}
			if err := checkUsers(users, stack, t.name(), check, t.res); err != nil {
				return out, t.failedErr(err)
			}
		}
		if t.mount != nil {
			t.res.WasEmpty = pr.Empty[t.probe]
		} else {
			t.res.WasEmpty = pr.Paths[t.host].Empty
		}
	}
	// Non-empty targets need the confirmation; without a stack, only a target with the
	// copy's own name may be overwritten (a new volume is empty, or the restore of mode 2
	// would write over a volume of another stack).
	// The operation's flag covers every item; mode 3 confirms target by target.
	allow := func(t *dataTarget) bool { return p.GetOverwriteNonempty() || t.item.GetOverwriteNonempty() }
	for _, t := range targets {
		if !t.res.WasEmpty && allow(t) && p.GetStackKey() == "" && t.item.GetTarget() != "" &&
			t.item.GetTarget() != t.item.GetSource() {
			return out, t.failed(agentv1.RestoreFailure_RESTORE_FAILURE_TARGET_OUTSIDE_STACK, t.name())
		}
	}
	var refused []string
	for _, t := range targets {
		if !t.res.WasEmpty && !allow(t) {
			refused = append(refused, t.name())
		}
	}
	if len(refused) > 0 && !check {
		for _, t := range targets {
			if !t.res.WasEmpty && !allow(t) {
				t.res.Failure = agentv1.RestoreFailure_RESTORE_FAILURE_TARGET_NOT_EMPTY
			}
		}
		return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_TARGET_NOT_EMPTY, strings.Join(refused, ", "))
	}

	// 4. Every source is a directory of the snapshot (restic ls), still before anything
	// is written (a legacy bind creates a missing host directory).
	repo, err := e.helperRepo(p.GetRepository())
	if err != nil {
		return out, err
	}
	r.progress("sources", -1)
	sources := &HelperRequest{Action: ActionSources, Repo: repo, Snapshot: p.GetSnapshotId()}
	for _, t := range targets {
		sources.Sources = append(sources.Sources, t.source)
		if t.host != "" {
			sources.HostSources = append(sources.HostSources, t.source)
		}
	}
	sr, err := e.runHelper(ctx, scan.Own, &svcSpec{opID: r.id, network: true, req: sources, timeout: 10 * time.Minute})
	if err != nil {
		return out, err
	}
	for _, m := range sr.ResticErrors {
		e.log().Warn("restic error", "operation_id", r.id, "message", bound(m))
	}
	if sr.Error != "" {
		err := helperFailure(sr)
		for _, t := range targets {
			if t.source == sr.What {
				return out, t.failedErr(err)
			}
		}
		return out, err
	}

	if check {
		// Nothing is written: the checks are the result (non-empty targets in was_empty,
		// running containers of the stack in in_use_by_stack).
		r.progress("done", 100)
		return out, nil
	}

	// 5. Restore item by item.
	n := len(targets)
	for i, t := range targets {
		step := "restore " + t.name()
		r.progress(step, int32(i*100/n))
		last := time.Time{}
		m, b := t.attach(targetMount, false)
		caps := restoreCaps
		if t.host != "" {
			caps = restoreHostCaps
		}
		// From here the target may be partly written, even when restic is stopped before it
		// reports any count (the central's partial-write alert relies on it).
		t.res.WriteStarted = true
		hr, err := e.runHelper(ctx, scan.Own, &svcSpec{
			opID: r.id, mounts: m, binds: b, network: true, caps: caps,
			req: &HelperRequest{Action: ActionRestore, Repo: repo, Snapshot: p.GetSnapshotId(), Source: t.source,
				Target: targetMount, AllowNonEmpty: allow(t)},
			onLine: func(line []byte) {
				var st struct {
					MessageType string  `json:"message_type"`
					PercentDone float64 `json:"percent_done"`
				}
				if json.Unmarshal(line, &st) != nil || st.MessageType != "status" || time.Since(last) < 2*time.Second {
					return
				}
				last = time.Now()
				r.progress(step, int32((float64(i)+min(max(st.PercentDone, 0), 1))*100/float64(n)))
			},
		})
		if err != nil {
			return out, err
		}
		for _, m := range hr.ResticErrors {
			e.log().Warn("restic error", "operation_id", r.id, "message", bound(m))
		}
		t.res.ResticExitCode = int32(hr.ExitCode)
		if s := hr.Summary; s != nil {
			t.res.TotalFiles, t.res.FilesRestored, t.res.FilesSkipped, t.res.FilesDeleted = s.TotalFiles, s.FilesRestored, s.FilesSkipped, s.FilesDeleted
			t.res.TotalBytes, t.res.BytesRestored = s.TotalBytes, s.BytesRestored
		}
		if hr.Error != "" {
			return out, t.failedErr(helperFailure(hr))
		}
		t.res.Done = true
	}
	r.progress("done", 100)
	return out, nil
}

// hostRootMount is the host's root directory, read-only, for the probe.
func hostRootMount() mount.Mount {
	return mount.Mount{Type: mount.TypeBind, Source: "/", Target: HostRoot, ReadOnly: true}
}

func (t *dataTarget) failed(code agentv1.RestoreFailure, what string) error {
	t.res.Failure = code
	return fail(code, what)
}

func (t *dataTarget) failedErr(err error) error {
	if fe, ok := err.(*failErr); ok {
		t.res.Failure = fe.code
	}
	return err
}

// helperFailure maps a helper error to a typed failure. The detail holds the helper's
// code and, for paths, the path (from the copy or the agent); never content.
func helperFailure(hr *HelperResult) error {
	code := agentv1.RestoreFailure_RESTORE_FAILURE_HELPER
	switch hr.Error {
	case HErrSourceMissing:
		code = agentv1.RestoreFailure_RESTORE_FAILURE_SOURCE_MISSING
	case HErrNotDir, HErrUnsupported:
		code = agentv1.RestoreFailure_RESTORE_FAILURE_UNSUPPORTED_PATH
	case HErrTargetNotEmpty:
		code = agentv1.RestoreFailure_RESTORE_FAILURE_TARGET_NOT_EMPTY
	case HErrRepository:
		code = agentv1.RestoreFailure_RESTORE_FAILURE_REPOSITORY
	case HErrRestic:
		code = agentv1.RestoreFailure_RESTORE_FAILURE_RESTIC
	case HErrFilesDiffer:
		code = agentv1.RestoreFailure_RESTORE_FAILURE_FILES_DIFFER
	case HErrCompose:
		code = agentv1.RestoreFailure_RESTORE_FAILURE_COMPOSE
	case HErrTooLarge:
		code = agentv1.RestoreFailure_RESTORE_FAILURE_DEFINITION_INVALID
	case HErrNoSpace:
		code = agentv1.RestoreFailure_RESTORE_FAILURE_NO_SPACE
	}
	// The detail is "<failure code>: <helper code> <what>", the helper code only when it
	// says more than the failure code.
	what := hr.Error
	if what == failureCode(code) {
		what = ""
	}
	if hr.What != "" {
		what = strings.TrimSpace(what + " " + hr.What)
	}
	return fail(code, what)
}
