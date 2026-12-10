package restore

import (
	"context"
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

func validateRecreate(op *agentv1.Operation) error {
	p := op.GetRestoreStackRecreate()
	if p == nil {
		return invalid("restore.stack.recreate parameters missing")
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
	return bounded(op.GetRestoreStackRecreate().GetTimeoutS(), defaultRecreateTime, maxRecreateTime)
}

// runRecreate recreates a stack on a node without Portainer from the definition stored in
// the copy (specification "come si ricrea uno stack senza Portainer"): a Compose project
// gets its files back in the original working directory and starts with Compose; a
// single container, or a stack whose files are not usable, is recreated from the Docker
// description. Volumes, their data and external networks are restored before (separate
// operations); this one refuses when they are missing.
func runRecreate(ctx context.Context, e *Executor, r *run, op *agentv1.Operation) (*agentv1.OperationResult, error) {
	p := op.GetRestoreStackRecreate()
	res := &agentv1.RestoreStackRecreateResult{}
	out := &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_RestoreStackRecreate{RestoreStackRecreate: res}}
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
	if len(missing) > 0 {
		return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_IMAGE_UNAVAILABLE, strings.Join(missing, ", "))
	}

	var started []string
	if compose {
		started, err = e.recreateCompose(ctx, r, scan.Own, bd, project, p, res)
	} else {
		started, err = e.recreateFromDescription(ctx, r, d, res)
	}
	if err != nil {
		return out, err
	}
	r.progress("health", -1)
	return out, e.waitUp(ctx, started, bounded(p.GetHealthTimeoutS(), defaultHealth, maxHealth), res)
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

	// 2. Compose up with the pinned binary, the socket and the files read-only.
	sock := socketSource(own)
	if sock == "" {
		return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_OWN_CONTAINER, "docker socket")
	}
	mounts := []mount.Mount{{Type: mount.TypeBind, Source: sock, Target: dockerSocket}}
	for _, rt := range roots {
		mounts = append(mounts, mount.Mount{Type: mount.TypeBind, Source: rt, Target: rt, ReadOnly: true})
	}
	r.progress("compose", -1)
	hr, err = e.runHelper(ctx, own, &svcSpec{
		opID: r.id, mounts: mounts, caps: []string{"DAC_READ_SEARCH"},
		req: &HelperRequest{Action: ActionComposeUp, Compose: &HelperCompose{
			Project: project, WorkingDir: c.WorkingDir, ConfigFiles: c.ConfigFiles, EnvFile: c.EnvironmentFile,
		}},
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

// recreateFromDescription creates every container with its inspected configuration,
// then starts the non one-off ones in dependency order.
func (e *Executor) recreateFromDescription(ctx context.Context, r *run, d *Description,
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
	// On a failure before the health wait, what this run created is removed, so a retry
	// does not stop at stack_exists. Containers that started but are not healthy stay,
	// for diagnosis (the result lists their states).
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
			e.log().Warn("container create failed", "operation_id", r.id, "container", name, "error", bound(err.Error()))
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
				if err := e.waitOne(ctx, dep.target, dep.healthy, defaultHealth); err != nil {
					return started, err
				}
			}
		}
		if _, err := e.API.ContainerStart(ctx, name, client.ContainerStartOptions{}); err != nil {
			if ctx.Err() != nil {
				return started, ctx.Err()
			}
			e.log().Warn("container start failed", "operation_id", r.id, "container", name, "error", bound(err.Error()))
			return started, fail(agentv1.RestoreFailure_RESTORE_FAILURE_START, name)
		}
		started = append(started, name)
	}
	ok = true
	return started, nil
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

// containerUp reads one container: running, not restarting, healthy when it has a
// healthcheck.
func (e *Executor) containerUp(ctx context.Context, name string) (*agentv1.RestoreContainerState, error) {
	c, err := e.API.ContainerInspect(ctx, name, client.ContainerInspectOptions{})
	if err != nil {
		return nil, err
	}
	st := &agentv1.RestoreContainerState{Name: name, RestartCount: uint32(max(c.Container.RestartCount, 0))}
	if s := c.Container.State; s != nil {
		st.Status = string(s.Status)
		if s.Health != nil {
			st.Health = string(s.Health.Status)
		}
		st.Up = s.Running && !s.Restarting && (s.Health == nil || s.Health.Status == container.Healthy)
	}
	return st, nil
}

func (e *Executor) poll() time.Duration {
	if e.Poll > 0 {
		return e.Poll
	}
	return time.Second
}

// waitOne waits for a dependency: running, or healthy when the condition asks for it.
func (e *Executor) waitOne(ctx context.Context, name string, healthy bool, limit time.Duration) error {
	deadline := time.Now().Add(limit)
	for {
		st, err := e.containerUp(ctx, name)
		if err == nil && (st.Up || !healthy && st.Status == "running") {
			return nil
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

// waitUp waits until every started container is up or the health timeout passes, and
// reports their states.
func (e *Executor) waitUp(ctx context.Context, names []string, limit time.Duration, res *agentv1.RestoreStackRecreateResult) error {
	deadline := time.Now().Add(limit)
	for {
		res.Containers = res.Containers[:0]
		allUp := true
		for _, n := range names {
			st, err := e.containerUp(ctx, n)
			if err != nil {
				st = &agentv1.RestoreContainerState{Name: n, Status: "missing"}
			}
			res.Containers = append(res.Containers, st)
			allUp = allUp && st.Up
		}
		if allUp {
			return nil
		}
		if time.Now().After(deadline) {
			var down []string
			for _, st := range res.Containers {
				if !st.Up {
					down = append(down, st.Name)
				}
			}
			return fail(agentv1.RestoreFailure_RESTORE_FAILURE_NOT_HEALTHY, strings.Join(down, ", "))
		}
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(e.poll()):
		}
	}
}
