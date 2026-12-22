package restore

import (
	"context"
	"errors"
	"path/filepath"
	"slices"
	"strings"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/api/types/network"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// recreateParams returns the parameters of restore.stack.recreate or restore.stack.check
// (the check runs the same checks and creates nothing).
func recreateParams(op *agentv1.Operation) *agentv1.RestoreStackRecreateParams {
	if op.GetType() == TypeStackCheck {
		return op.GetRestoreStackCheck()
	}
	return op.GetRestoreStackRecreate()
}

func validateRecreate(op *agentv1.Operation) error {
	p := recreateParams(op)
	if p == nil {
		return invalid("%s parameters missing", op.GetType())
	}
	if err := validRepository(p.GetRepository()); err != nil {
		return err
	}
	if !snapshotPattern.MatchString(p.GetMetaSnapshotId()) {
		return invalid("invalid snapshot id")
	}
	switch p.GetSource() {
	case agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_COMPOSE_FILES,
		agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_DOCKER_DESCRIPTION:
	default:
		return invalid("invalid definition source")
	}
	return nil
}

func recreateTimeout(op *agentv1.Operation) time.Duration {
	if op.GetType() == TypeStackCheck {
		return bounded(recreateParams(op).GetTimeoutS(), defaultImageTimeout, maxRecreateTime)
	}
	return bounded(recreateParams(op).GetTimeoutS(), defaultRecreateTime, maxRecreateTime)
}

// runRecreate recreates a stack on a node without Portainer from the definition stored in
// the copy (specification "come si ricrea uno stack senza Portainer"): a Compose project
// gets its files back in the original working directory and starts with Compose; a
// single container, or a stack whose files are not usable, is recreated from the Docker
// description. Volumes, their data and external networks are restored before (separate
// operations); this one refuses when they are missing.
func runRecreate(ctx context.Context, e *Executor, r *run, op *agentv1.Operation) (*agentv1.OperationResult, error) {
	p := recreateParams(op)
	check := op.GetType() == TypeStackCheck
	res := &agentv1.RestoreStackRecreateResult{}
	out := &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_RestoreStackRecreate{RestoreStackRecreate: res}}
	if check {
		out.TypedResult = &agentv1.OperationResult_RestoreStackCheck{RestoreStackCheck: res}
	}
	r.progress("definition", -1)
	scan, err := e.Scanner.Scan(ctx)
	if err != nil {
		return out, err
	}
	if scan.Own == nil {
		return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_OWN_CONTAINER, "")
	}
	bd, err := e.fetchBundle(ctx, r, scan.Own, p.GetRepository(), p.GetMetaSnapshotId())
	if err != nil {
		return out, err
	}
	d := bd.Docker
	if d == nil || len(d.Containers) == 0 {
		return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_DEFINITION_MISSING, "docker description")
	}
	project, err := d.composeProject()
	if err != nil {
		return out, err
	}
	compose := p.GetSource() == agentv1.RestoreDefinitionSource_RESTORE_DEFINITION_SOURCE_COMPOSE_FILES
	switch {
	case project != "":
		if !composeProjectPattern.MatchString(project) {
			return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_DEFINITION_INVALID, "project name")
		}
		res.StackKey = "compose:" + project
	case len(d.Containers) == 1 && !compose:
		res.StackKey = "container:" + d.Containers[0].Name
	default:
		return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_DEFINITION_INVALID, "not a compose project")
	}

	// Names: no container of the project, nor with a name of the description.
	r.progress("check", -1)
	if scan.Stack(res.StackKey) != nil {
		res.Conflicts = append(res.Conflicts, res.StackKey)
	}
	all, err := e.allContainers(ctx)
	if err != nil {
		return out, err
	}
	for _, c := range d.Containers {
		if slices.ContainsFunc(all, func(x inspected) bool { return x.name == c.Name }) {
			res.Conflicts = append(res.Conflicts, c.Name)
		}
	}
	if len(res.Conflicts) > 0 {
		return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_STACK_EXISTS, strings.Join(res.Conflicts, ", "))
	}

	// Images before anything is written (specification: checked before recreating).
	r.progress("images", -1)
	res.Images = e.checkImages(ctx, d, p.GetPull())
	var missing []string
	for _, im := range res.Images {
		if im.State == agentv1.RestoreImageState_RESTORE_IMAGE_STATE_UNAVAILABLE {
			missing = append(missing, im.Reference)
		}
	}
	if check {
		// The check goes on without the images: in a migration a local image reaches this node
		// only in the pre-copy, and a refused setting must show before that. Missing images are
		// reported last (res.Images lists them either way).
		if err := e.checkRecreate(ctx, r, scan.Own, bd, d, project, compose, p, res); err != nil {
			return out, err
		}
	}
	if len(missing) > 0 {
		return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_IMAGE_UNAVAILABLE, strings.Join(missing, ", "))
	}
	if check {
		return out, nil
	}
	health := bounded(p.GetHealthTimeoutS(), defaultHealth, maxHealth)
	var started []string
	if compose {
		started, err = e.recreateCompose(ctx, r, scan.Own, bd, project, p, res)
	} else {
		r.progress("host_access", -1)
		if err := e.checkDescriptionAccess(ctx, r, scan.Own, d, res); err != nil {
			return out, err
		}
		started, err = e.recreateFromDescription(ctx, r, d, health, res)
	}
	if err != nil {
		return out, err
	}
	r.progress("health", -1)
	return out, e.waitUp(ctx, started, health, completedServices(d), res)
}

// composeRoots returns the directories to mount for the files: the working directory
// and the directory of every file outside it; nested directories are covered by their
// parent (same rule as the definition read).
func composeRoots(wd string, files []HelperFile) []string {
	dirs := []string{wd}
	for _, f := range files {
		dirs = append(dirs, filepath.Dir(f.Path))
	}
	slices.Sort(dirs)
	dirs = slices.Compact(dirs)
	var out []string
	for _, d := range dirs {
		if !slices.ContainsFunc(out, func(p string) bool { return within(d, p) }) {
			out = append(out, d)
		}
	}
	return out
}

func (e *Executor) recreateCompose(ctx context.Context, r *run, own *inventory.Container, bd *Bundle, project string,
	p *agentv1.RestoreStackRecreateParams, res *agentv1.RestoreStackRecreateResult) ([]string, error) {
	c := bd.Compose
	if c == nil || len(c.ConfigFiles) == 0 || len(c.MissingFiles) > 0 {
		// "Definition moved" (stage 4): the files are not complete; the description is the fallback.
		return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_DEFINITION_MISSING, "compose files")
	}
	root := e.dockerRoot(ctx)
	if err := hostPathOK(c.WorkingDir, root); err != nil {
		return nil, err
	}
	files, err := c.decodeFiles()
	if err != nil {
		return nil, err
	}
	for _, f := range files {
		if err := hostPathOK(f.Path, root); err != nil {
			return nil, err
		}
	}
	for _, cf := range append(slices.Clone(c.ConfigFiles), nonEmpty(c.EnvironmentFile)...) {
		if !slices.ContainsFunc(files, func(f HelperFile) bool { return f.Path == cf }) {
			return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_DEFINITION_MISSING, cf)
		}
	}
	roots := composeRoots(c.WorkingDir, files)
	for _, rt := range roots {
		if err := hostPathOK(rt, root); err != nil {
			return nil, err
		}
	}
	// The roots themselves: no symlink on the way (Docker follows them), each a
	// directory or missing; checked on the host's root, nothing created.
	r.progress("paths", -1)
	infos, err := e.probePaths(ctx, r, own, roots)
	if err != nil {
		return nil, err
	}
	for _, rt := range roots {
		if info, ok := infos[rt]; !ok || info.Symlink || info.Error || info.Exists && !info.Dir {
			return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_UNSUPPORTED_PATH, rt)
		}
	}

	// 1. Files back to their original paths (legacy binds create a missing directory).
	r.progress("files", -1)
	var binds []string
	for _, rt := range roots {
		binds = append(binds, rt+":"+rt)
	}
	hr, err := e.runHelper(ctx, own, &svcSpec{
		opID: r.id, binds: binds, caps: []string{"DAC_OVERRIDE"}, timeout: 2 * time.Minute,
		req: &HelperRequest{Action: ActionWriteFiles, Roots: roots, Files: files, Confirm: p.GetConfirmOverwriteFiles()},
	})
	if err != nil {
		return nil, err
	}
	res.FilesWritten, res.FilesUnchanged, res.FilesDiffer = hr.Written, hr.Unchanged, hr.Differ
	if hr.Error != "" {
		return nil, helperFailure(hr)
	}

	sock := socketSource(own)
	if sock == "" {
		return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_OWN_CONTAINER, "docker socket")
	}
	var filesRO []mount.Mount
	for _, rt := range roots {
		filesRO = append(filesRO, mount.Mount{Type: mount.TypeBind, Source: rt, Target: rt, ReadOnly: true})
	}
	hc := &HelperCompose{Project: project, WorkingDir: c.WorkingDir, ConfigFiles: c.ConfigFiles, EnvFile: c.EnvironmentFile}

	// 2. The project model (Compose config, no Engine) through the host-access rule.
	r.progress("host_access", -1)
	hr, err = e.runHelper(ctx, own, &svcSpec{opID: r.id, mounts: filesRO, caps: []string{"DAC_READ_SEARCH"},
		timeout: 2 * time.Minute, req: &HelperRequest{Action: ActionComposeConfig, Compose: hc}})
	if err != nil {
		return nil, err
	}
	if hr.Error != "" || hr.Config == nil {
		return nil, helperFailure(hr)
	}
	refused := slices.Clone(hr.Config.Unsafe)
	var uses []hostUse
	for _, b := range hr.Config.Binds {
		uses = append(uses, hostUse{owner: b.Service, path: b.Source, readOnly: b.ReadOnly})
	}
	vc := &volumeCache{e: e}
	for _, v := range hr.Config.Volumes {
		if v.Device != "" {
			uses = append(uses, hostUse{owner: "volume " + v.Name, path: v.Device, device: true})
			continue
		}
		if !objectNamePattern.MatchString(v.Name) {
			continue
		}
		dev, err := vc.device(ctx, v.Name) // an existing volume keeps its own options
		if err != nil {
			return nil, err
		}
		if dev != "" {
			uses = append(uses, hostUse{owner: "volume " + v.Name, path: dev, device: true})
		}
	}
	more, err := e.checkHostUses(ctx, r, own, uses, root, sock)
	if err != nil {
		return nil, err
	}
	if refused = append(refused, more...); len(refused) > 0 {
		res.UnsafeSettings = refused
		return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_UNSAFE_SETTING, strings.Join(refused, ", "))
	}

	// 3. Compose up with the pinned binary, the socket and the files read-only.
	mounts := append([]mount.Mount{{Type: mount.TypeBind, Source: sock, Target: dockerSocket}}, filesRO...)
	r.progress("compose", -1)
	hr, err = e.runHelper(ctx, own, &svcSpec{
		opID: r.id, mounts: mounts, caps: []string{"DAC_READ_SEARCH"},
		req: &HelperRequest{Action: ActionComposeUp, Compose: hc},
	})
	if err != nil {
		return nil, err
	}
	res.ComposeExitCode = int32(hr.ExitCode)
	if hr.Error != "" {
		return nil, helperFailure(hr)
	}
	scan, err := e.Scanner.Scan(ctx)
	if err != nil {
		return nil, err
	}
	var started []string
	if st := scan.Stack("compose:" + project); st != nil {
		for _, ct := range st.Containers {
			if ct.Compose == nil || !ct.Compose.Oneoff {
				started = append(started, ct.Name)
			}
		}
	}
	return started, nil
}

// probePaths resolves host paths in a probe container (the host's root read-only, no
// network, no secret): real path, symlinks crossed, type.
func (e *Executor) probePaths(ctx context.Context, r *run, own *inventory.Container, paths []string) (map[string]PathInfo, error) {
	if len(paths) == 0 {
		return map[string]PathInfo{}, nil
	}
	pr, err := e.runHelper(ctx, own, &svcSpec{opID: r.id, caps: []string{"DAC_READ_SEARCH"}, timeout: 2 * time.Minute,
		mounts: []mount.Mount{hostRootMount()}, req: &HelperRequest{Action: ActionProbe, Paths: paths}})
	if err != nil {
		return nil, err
	}
	if pr.Error != "" {
		return nil, helperFailure(pr)
	}
	return pr.Paths, nil
}

// checkHostUses applies the path rule to each host use, on the path given and on its
// real path (Docker and mount(2) follow symlinks), and returns the refused ones.
func (e *Executor) checkHostUses(ctx context.Context, r *run, own *inventory.Container, uses []hostUse,
	root, socket string) ([]string, error) {
	refused := checkUses(uses, root, socket)
	var paths []string
	for _, u := range uses {
		if isAbsClean(u.path) {
			paths = appendUnique(paths, u.path)
		}
	}
	slices.Sort(paths)
	infos, err := e.probePaths(ctx, r, own, paths)
	if err != nil {
		return nil, err
	}
	for _, u := range uses {
		info, ok := infos[u.path]
		switch {
		case !ok:
		case info.Error:
			refused = appendUnique(refused, u.owner+": unreadable path "+u.path)
		case info.Real != "" && info.Real != u.path:
			ru := u
			ru.path = info.Real
			for _, x := range checkUses([]hostUse{ru}, root, socket) {
				refused = appendUnique(refused, x+" (from "+u.path+")")
			}
		}
	}
	return refused, nil
}

// checkDescriptionAccess applies the host-access rule to the Docker description: the
// settings of each container, its binds, and the devices of the bind-backed volumes it
// mounts (existing ones; a missing volume fails later with volume_missing).
func (e *Executor) checkDescriptionAccess(ctx context.Context, r *run, own *inventory.Container, d *Description,
	res *agentv1.RestoreStackRecreateResult) error {
	var refused []string
	var uses []hostUse
	vc := &volumeCache{e: e}
	names := map[string]bool{}
	for _, c := range d.Containers {
		names[c.Name] = true
	}
	for i := range d.Containers {
		c := &d.Containers[i]
		a, u := descHostAccess(c, names)
		for _, x := range a.refused() {
			refused = append(refused, c.Name+": "+x)
		}
		uses = append(uses, u...)
		for _, v := range descVolumes(c) {
			dev, err := vc.device(ctx, v)
			if err != nil {
				return err
			}
			if dev != "" {
				uses = append(uses, hostUse{owner: c.Name, path: dev, device: true})
			}
		}
	}
	more, err := e.checkHostUses(ctx, r, own, uses, e.dockerRoot(ctx), socketSource(own))
	if err != nil {
		return err
	}
	if refused = append(refused, more...); len(refused) > 0 {
		res.UnsafeSettings = refused
		return fail(agentv1.RestoreFailure_RESTORE_FAILURE_UNSAFE_SETTING, strings.Join(refused, ", "))
	}
	return nil
}

// recreateFromDescription creates every container with its inspected configuration,
// then starts the non one-off ones in dependency order.
func (e *Executor) recreateFromDescription(ctx context.Context, r *run, d *Description, health time.Duration,
	res *agentv1.RestoreStackRecreateResult) ([]string, error) {
	byName := map[string]*DescContainer{}
	for i := range d.Containers {
		byName[d.Containers[i].Name] = &d.Containers[i]
	}
	// Networks and named volumes must exist (restored before, with their settings).
	for _, c := range d.Containers {
		for _, n := range descNetworks(&c) {
			if _, err := e.API.NetworkInspect(ctx, n, client.NetworkInspectOptions{}); cerrdefs.IsNotFound(err) {
				res.Conflicts = appendUnique(res.Conflicts, "network "+n)
			} else if err != nil {
				return nil, err
			}
		}
	}
	if len(res.Conflicts) > 0 {
		return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_NETWORK_MISSING, strings.Join(res.Conflicts, ", "))
	}
	for _, c := range d.Containers {
		for _, v := range descVolumes(&c) {
			if _, err := e.API.VolumeInspect(ctx, v, client.VolumeInspectOptions{}); cerrdefs.IsNotFound(err) {
				res.Conflicts = appendUnique(res.Conflicts, "volume "+v)
			} else if err != nil {
				return nil, err
			}
		}
	}
	if len(res.Conflicts) > 0 {
		return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_VOLUME_MISSING, strings.Join(res.Conflicts, ", "))
	}

	deps := dependencies(d)
	order, cycle := startOrder(d, deps)
	if cycle {
		e.log().Warn("dependency cycle in the description: name order used for the rest", "operation_id", r.id)
	}
	// On a create or start failure, what this run created is removed, so a retry does not
	// stop at stack_exists. Containers that started but are not healthy stay, for
	// diagnosis (the result lists their states), also when a dependency does not get
	// there in the health timeout.
	var created []string
	ok := false
	defer func() {
		if ok {
			return
		}
		rctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), time.Minute)
		defer cancel()
		for _, id := range created {
			_, _ = e.API.ContainerRemove(rctx, id, client.ContainerRemoveOptions{Force: true})
		}
	}()
	r.progress("create", -1)
	for _, name := range order {
		c := byName[name]
		cfg, hc := createConfig(c)
		opts := client.ContainerCreateOptions{Name: name, Config: cfg, HostConfig: hc}
		if c.NetworkSettings != nil && len(c.NetworkSettings.Networks) > 0 && !strings.HasPrefix(string(c.HostConfig.NetworkMode), "container:") {
			opts.NetworkingConfig = &network.NetworkingConfig{EndpointsConfig: c.NetworkSettings.Networks}
		}
		cr, err := e.API.ContainerCreate(ctx, opts)
		if err != nil {
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			e.log().Warn("container create failed", "operation_id", r.id, "container", name, "error_class", errClass(err))
			return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_START, "create "+name)
		}
		created = append(created, cr.ID)
	}
	r.progress("start", -1)
	var started []string
	for _, name := range order {
		c := byName[name]
		if c.Config.Labels[inventory.LabelOneoff] == "True" {
			continue
		}
		for _, dep := range deps[name] {
			if slices.Contains(started, dep.target) {
				if err := e.waitOne(ctx, dep.target, dep.cond, health); err != nil {
					var fe *failErr
					if errors.As(err, &fe) && fe.code == agentv1.RestoreFailure_RESTORE_FAILURE_NOT_HEALTHY {
						ok = true // started containers stay (resolved point 13)
						e.states(ctx, started, completedServices(d), res)
					}
					return started, err
				}
			}
		}
		if _, err := e.API.ContainerStart(ctx, name, client.ContainerStartOptions{}); err != nil {
			if ctx.Err() != nil {
				return started, ctx.Err()
			}
			e.log().Warn("container start failed", "operation_id", r.id, "container", name, "error_class", errClass(err))
			return started, fail(agentv1.RestoreFailure_RESTORE_FAILURE_START, name)
		}
		started = append(started, name)
	}
	ok = true
	return started, nil
}

// errClass names the kind of an Engine error for the local log: the Engine's message can
// echo the container's configuration (environment values included).
func errClass(err error) string {
	switch {
	case cerrdefs.IsNotFound(err):
		return "not_found"
	case cerrdefs.IsConflict(err) || cerrdefs.IsAlreadyExists(err):
		return "conflict"
	case cerrdefs.IsInvalidArgument(err):
		return "invalid_argument"
	case cerrdefs.IsPermissionDenied(err) || cerrdefs.IsUnauthorized(err):
		return "permission_denied"
	case cerrdefs.IsUnavailable(err):
		return "unavailable"
	case cerrdefs.IsDeadlineExceeded(err):
		return "deadline_exceeded"
	case cerrdefs.IsInternal(err):
		return "internal"
	}
	return "other"
}

// createConfig turns a described container into create options. The image is taken by
// reference (Config.Image), never by the origin's image ID (K8), unless there is none. A
// container in another container's network namespace shows that container's hostname
// and image-exposed ports in its inspect document; the Engine refuses them at create
// ("conflicting options: hostname and the network mode", stage 10 integration test), so
// the settings owned by the namespace are cleared.
func createConfig(c *DescContainer) (*container.Config, *container.HostConfig) {
	cfg, hc := *c.Config, *c.HostConfig
	if cfg.Image == "" {
		cfg.Image = c.Image
	}
	// The Engine applies its default masked and read-only /proc paths when these are
	// nil; an empty list from the copy would unmask them (host-access rule).
	hc.MaskedPaths, hc.ReadonlyPaths = nil, nil
	if strings.HasPrefix(string(hc.NetworkMode), "container:") {
		cfg.Hostname, cfg.Domainname, cfg.ExposedPorts = "", "", nil
		hc.PortBindings, hc.PublishAllPorts, hc.Links = nil, false, nil
		hc.DNS, hc.DNSSearch, hc.DNSOptions, hc.ExtraHosts = nil, nil, nil, nil
	}
	return &cfg, &hc
}

// descNetworks lists the user networks a container joins (not bridge, host, none, or
// another container's namespace).
func descNetworks(c *DescContainer) []string {
	var out []string
	mode := string(c.HostConfig.NetworkMode)
	if mode != "" && !predefinedNetworks[mode] && !strings.HasPrefix(mode, "container:") {
		out = append(out, mode)
	}
	if c.NetworkSettings != nil && !strings.HasPrefix(mode, "container:") {
		for n := range c.NetworkSettings.Networks {
			if !predefinedNetworks[n] && !slices.Contains(out, n) {
				out = append(out, n)
			}
		}
	}
	slices.Sort(out)
	return out
}

// descVolumes lists the named volumes a container mounts (anonymous ones are created
// fresh by the Engine; stage 4 reports them).
func descVolumes(c *DescContainer) []string {
	var out []string
	for _, b := range c.HostConfig.Binds {
		src, _, _ := strings.Cut(b, ":")
		if src != "" && !strings.HasPrefix(src, "/") {
			out = appendUnique(out, src)
		}
	}
	for _, m := range c.HostConfig.Mounts {
		if m.Type == mount.TypeVolume && m.Source != "" {
			out = appendUnique(out, m.Source)
		}
	}
	return out
}

func appendUnique(s []string, v string) []string {
	if slices.Contains(s, v) {
		return s
	}
	return append(s, v)
}

func nonEmpty(s string) []string {
	if s == "" {
		return nil
	}
	return []string{s}
}

// containerUp reads one container: up when running, not restarting and healthy when it
// has a healthcheck; or, done, when it exited with code 0 and is a run-once container: a
// service another waits for with service_completed_successfully (oneShot), or one whose
// restart policy does not start it again after a clean exit ("no", on-failure).
func (e *Executor) containerUp(ctx context.Context, name string, oneShot map[string]bool) (*agentv1.RestoreContainerState, error) {
	c, err := e.API.ContainerInspect(ctx, name, client.ContainerInspectOptions{})
	if err != nil {
		return nil, err
	}
	st := &agentv1.RestoreContainerState{Name: name, RestartCount: uint32(max(c.Container.RestartCount, 0))}
	if s := c.Container.State; s != nil {
		st.Status = string(s.Status)
		st.ExitCode = int32(s.ExitCode)
		if s.Health != nil {
			st.Health = string(s.Health.Status)
		}
		runOnce := c.Container.Config != nil && oneShot[c.Container.Config.Labels[inventory.LabelService]]
		if hc := c.Container.HostConfig; hc != nil {
			switch hc.RestartPolicy.Name {
			case "", container.RestartPolicyDisabled, container.RestartPolicyOnFailure:
				runOnce = true
			}
		}
		st.Up = s.Running && !s.Restarting && (s.Health == nil || s.Health.Status == container.Healthy) ||
			exitedClean(s) && runOnce
	}
	return st, nil
}

// exitedClean reports a container that exited with code 0 and is not being restarted.
func exitedClean(s *container.State) bool {
	return s.Status == container.StateExited && !s.Restarting && s.ExitCode == 0
}

func (e *Executor) poll() time.Duration {
	if e.Poll > 0 {
		return e.Poll
	}
	return time.Second
}

// waitOne waits for a dependency until its condition holds: service_started, running
// or exited with code 0; service_healthy, running and healthy (or no healthcheck);
// service_completed_successfully, exited with code 0 (another exit code fails at once).
func (e *Executor) waitOne(ctx context.Context, name, cond string, limit time.Duration) error {
	deadline := time.Now().Add(limit)
	for {
		c, err := e.API.ContainerInspect(ctx, name, client.ContainerInspectOptions{})
		if err == nil && c.Container.State != nil {
			s := c.Container.State
			healthy := s.Running && !s.Restarting && (s.Health == nil || s.Health.Status == container.Healthy)
			switch cond {
			case condCompleted:
				if exitedClean(s) {
					return nil
				}
				if s.Status == container.StateExited && !s.Restarting {
					return fail(agentv1.RestoreFailure_RESTORE_FAILURE_NOT_HEALTHY, name)
				}
			case condHealthy:
				if healthy {
					return nil
				}
			default:
				if s.Running || exitedClean(s) {
					return nil
				}
			}
		}
		if time.Now().After(deadline) {
			return fail(agentv1.RestoreFailure_RESTORE_FAILURE_NOT_HEALTHY, name)
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(e.poll()):
		}
	}
}

// states reads the state of every started container into the result.
func (e *Executor) states(ctx context.Context, names []string, oneShot map[string]bool, res *agentv1.RestoreStackRecreateResult) bool {
	res.Containers = res.Containers[:0]
	allUp := true
	for _, n := range names {
		st, err := e.containerUp(ctx, n, oneShot)
		if err != nil {
			st = &agentv1.RestoreContainerState{Name: n, Status: "missing"}
		}
		res.Containers = append(res.Containers, st)
		allUp = allUp && st.Up
	}
	return allUp
}

// waitUp waits until every started container is up, stable for the health rule's window,
// or the health timeout passes, and reports their states.
func (e *Executor) waitUp(ctx context.Context, names []string, limit time.Duration, oneShot map[string]bool,
	res *agentv1.RestoreStackRecreateResult) error {
	states, up, _ := e.waitHealthy(ctx, names, limit, oneShot)
	res.Containers = states
	if up {
		return nil
	}
	if ctx.Err() != nil {
		return ctx.Err()
	}
	return fail(agentv1.RestoreFailure_RESTORE_FAILURE_NOT_HEALTHY, downNames(states))
}

// checkRecreate runs the checks of restore.stack.recreate without writing or creating
// anything (restore.stack.check): for the Compose route, the files that differ (compared,
// never written) and the host-access rule on the project model read from a copy of the
// files in the service container's tmpfs; for the description route, the host-access
// rule. Refused settings come first; files that differ fail only without the confirmation.
func (e *Executor) checkRecreate(ctx context.Context, r *run, own *inventory.Container, bd *Bundle, d *Description,
	project string, compose bool, p *agentv1.RestoreStackRecreateParams, res *agentv1.RestoreStackRecreateResult) error {
	r.progress("host_access", -1)
	if !compose {
		return e.checkDescriptionAccess(ctx, r, own, d, res)
	}
	c := bd.Compose
	if c == nil || len(c.ConfigFiles) == 0 || len(c.MissingFiles) > 0 {
		return fail(agentv1.RestoreFailure_RESTORE_FAILURE_DEFINITION_MISSING, "compose files")
	}
	root := e.dockerRoot(ctx)
	if err := hostPathOK(c.WorkingDir, root); err != nil {
		return err
	}
	files, err := c.decodeFiles()
	if err != nil {
		return err
	}
	for _, f := range files {
		if err := hostPathOK(f.Path, root); err != nil {
			return err
		}
	}
	for _, cf := range append(slices.Clone(c.ConfigFiles), nonEmpty(c.EnvironmentFile)...) {
		if !slices.ContainsFunc(files, func(f HelperFile) bool { return f.Path == cf }) {
			return fail(agentv1.RestoreFailure_RESTORE_FAILURE_DEFINITION_MISSING, cf)
		}
	}
	roots := composeRoots(c.WorkingDir, files)
	infos, err := e.probePaths(ctx, r, own, roots)
	if err != nil {
		return err
	}
	var existing []mount.Mount
	var existingRoots []string
	for _, rt := range roots {
		info, ok := infos[rt]
		if !ok || info.Symlink || info.Error || info.Exists && !info.Dir {
			return fail(agentv1.RestoreFailure_RESTORE_FAILURE_UNSUPPORTED_PATH, rt)
		}
		if info.Exists {
			// Mounted read-only with the mount API: a missing source is never created.
			existing = append(existing, mount.Mount{Type: mount.TypeBind, Source: rt, Target: rt, ReadOnly: true})
			existingRoots = append(existingRoots, rt)
		}
	}
	// 1. Files that differ: compared in place, nothing written.
	if len(existing) > 0 {
		var inExisting []HelperFile
		for _, f := range files {
			if slices.ContainsFunc(existingRoots, func(rt string) bool { return within(f.Path, rt) }) {
				inExisting = append(inExisting, f)
			} else {
				res.FilesWritten = append(res.FilesWritten, f.Path)
			}
		}
		hr, err := e.runHelper(ctx, own, &svcSpec{opID: r.id, mounts: existing, caps: []string{"DAC_READ_SEARCH"},
			timeout: 2 * time.Minute, req: &HelperRequest{Action: ActionWriteFiles, Roots: existingRoots, Files: inExisting, DryRun: true}})
		if err != nil {
			return err
		}
		if hr.Error != "" {
			return helperFailure(hr)
		}
		res.FilesWritten = append(res.FilesWritten, hr.Written...)
		res.FilesUnchanged, res.FilesDiffer = hr.Unchanged, hr.Differ
	} else {
		for _, f := range files {
			res.FilesWritten = append(res.FilesWritten, f.Path)
		}
	}
	// 2. The model from a copy of the files in tmpfs, through the host-access rule.
	hc := &HelperCompose{Project: project, WorkingDir: c.WorkingDir, ConfigFiles: c.ConfigFiles, EnvFile: c.EnvironmentFile}
	hr, err := e.runHelper(ctx, own, &svcSpec{opID: r.id, tmpfs: roots, timeout: 2 * time.Minute,
		req: &HelperRequest{Action: ActionComposeConfig, Compose: hc, Roots: roots, Files: files, TmpCopy: true}})
	if err != nil {
		return err
	}
	if hr.Error != "" || hr.Config == nil {
		return helperFailure(hr)
	}
	refused := slices.Clone(hr.Config.Unsafe)
	var uses []hostUse
	for _, b := range hr.Config.Binds {
		uses = append(uses, hostUse{owner: b.Service, path: b.Source, readOnly: b.ReadOnly})
	}
	vc := &volumeCache{e: e}
	for _, v := range hr.Config.Volumes {
		if v.Device != "" {
			uses = append(uses, hostUse{owner: "volume " + v.Name, path: v.Device, device: true})
			continue
		}
		if !objectNamePattern.MatchString(v.Name) {
			continue
		}
		dev, err := vc.device(ctx, v.Name)
		if err != nil {
			return err
		}
		if dev != "" {
			uses = append(uses, hostUse{owner: "volume " + v.Name, path: dev, device: true})
		}
	}
	sock := socketSource(own)
	if sock == "" {
		return fail(agentv1.RestoreFailure_RESTORE_FAILURE_OWN_CONTAINER, "docker socket")
	}
	more, err := e.checkHostUses(ctx, r, own, uses, root, sock)
	if err != nil {
		return err
	}
	if refused = append(refused, more...); len(refused) > 0 {
		res.UnsafeSettings = refused
		return fail(agentv1.RestoreFailure_RESTORE_FAILURE_UNSAFE_SETTING, strings.Join(refused, ", "))
	}
	if len(res.FilesDiffer) > 0 && !p.GetConfirmOverwriteFiles() {
		return fail(agentv1.RestoreFailure_RESTORE_FAILURE_FILES_DIFFER, "")
	}
	return nil
}
