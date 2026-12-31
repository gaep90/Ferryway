package migration

import (
	"context"
	"errors"
	"fmt"
	"net/netip"
	"regexp"
	"slices"
	"strings"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/distribution/reference"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/api/types/network"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/restore"
)

// migration.check (arrival node, read only; agent design points 2-3, 5, 10, 12-14; P20,
// P24). Names, paths, ports and references come from the central and are only read: the
// answer is states (exists, empty, file, free space, holder), never a file name inside a path.
// One probe container reads the host: the stage 10 probe profile (host / read-only at
// /host, no network, DAC_READ_SEARCH, no-new-privileges), plus the volumes whose emptiness
// matters, read-only.

const (
	containerdRoot   = "/var/lib/containerd"
	registryTimeout  = 30 * time.Second
	defaultDockerDir = "/var/lib/docker"
)

var (
	interfacePattern = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_.@-]{0,14}$`)
	ownIDPattern     = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9-]{0,63}$`)
)

func validPath(p string) bool {
	return isAbsClean(p) && len(p) <= 4096 && !strings.ContainsRune(p, 0)
}

func validateCheck(op *agentv1.Operation) error {
	p := op.GetMigrationCheck()
	if p == nil {
		return invalid("migration.check parameters missing")
	}
	if !restore.StackKeyPattern.MatchString(p.GetProjectKey()) {
		return invalid("invalid project key")
	}
	if len(p.GetContainerNames()) > maxNames || len(p.GetVolumes()) > maxNames || len(p.GetBindPaths()) > maxNames ||
		len(p.GetPorts()) > maxNames || len(p.GetNetworks()) > 100 || len(p.GetImageRefs()) > maxNames || len(p.GetSpace()) > 3*maxNames {
		return invalid("too many items")
	}
	for _, n := range p.GetContainerNames() {
		if !restore.ObjectNamePattern.MatchString(n) {
			return invalid("invalid container name")
		}
	}
	for _, v := range p.GetVolumes() {
		if !restore.ObjectNamePattern.MatchString(v.GetName()) {
			return invalid("invalid volume name")
		}
	}
	for _, b := range append(slices.Clone(p.GetBindPaths()), p.GetOwnPaths()...) {
		if !validPath(b) {
			return invalid("invalid bind path")
		}
	}
	for _, port := range p.GetPorts() {
		if ip := port.GetHostIp(); ip != "" {
			if _, err := netip.ParseAddr(ip); err != nil {
				return invalid("invalid host ip")
			}
		}
		if port.GetHostPort() > 65535 {
			return invalid("invalid port")
		}
	}
	for _, n := range p.GetNetworks() {
		if n.GetSpec() == nil || !restore.ObjectNamePattern.MatchString(n.GetSpec().GetName()) {
			return invalid("invalid network")
		}
		if o := n.GetParentOverride(); o != "" && !interfacePattern.MatchString(o) {
			return invalid("invalid parent interface")
		}
		if len(n.GetFixedIpv4()) > maxAddresses || len(n.GetFixedIpv6()) > maxAddresses {
			return invalid("too many addresses")
		}
		for _, a := range append(slices.Clone(n.GetFixedIpv4()), n.GetFixedIpv6()...) {
			if _, err := netip.ParseAddr(a); err != nil {
				return invalid("invalid address")
			}
		}
	}
	for _, r := range p.GetImageRefs() {
		if _, err := reference.ParseNormalizedNamed(r); err != nil {
			return invalid("invalid image reference")
		}
	}
	for _, s := range p.GetSpace() {
		switch s.GetKind() {
		case "volume", "bind", "image":
		default:
			return invalid("invalid space item")
		}
		if s.GetKind() == "bind" && !validPath(s.GetName()) {
			return invalid("invalid space item")
		}
	}
	for _, id := range p.GetOwnMigrationIds() {
		if !ownIDPattern.MatchString(id) {
			return invalid("invalid migration id")
		}
	}
	return nil
}

func runCheck(ctx context.Context, o *Ops, op *restore.Op, p *agentv1.Operation) (*agentv1.OperationResult, error) {
	params := p.GetMigrationCheck()
	res := &agentv1.MigrationCheckResult{}
	out := &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_MigrationCheck{MigrationCheck: res}}
	op.Progress("engine", -1)
	info, err := o.API.Info(ctx, client.InfoOptions{})
	if err != nil {
		return out, dockerFail("info", err)
	}
	res.Platform = platformOf(info)
	dockerRoot := info.Info.DockerRootDir
	if dockerRoot == "" {
		dockerRoot = defaultDockerDir
	}
	containers, err := o.allContainers(ctx)
	if err != nil {
		return out, err
	}
	list, err := o.API.NetworkList(ctx, client.NetworkListOptions{})
	if err != nil {
		return out, dockerFail("network_list", err)
	}
	existing := make([]network.Inspect, 0, len(list.Items))
	for _, n := range list.Items {
		existing = append(existing, network.Inspect{Network: n.Network})
	}

	// Names, and the volumes whose content the probe must look at.
	res.Names = append(res.Names, projectState(params.GetProjectKey(), containers))
	byName := map[string]bool{}
	for _, c := range containers {
		byName[ctrName(c)] = true
	}
	for _, n := range params.GetContainerNames() {
		st := agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_FREE
		if byName[n] {
			st = agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_TAKEN
		}
		res.Names = append(res.Names, &agentv1.MigrationNameState{Kind: "container", Name: n, Status: st})
	}
	own := map[string]bool{}
	for _, id := range params.GetOwnMigrationIds() {
		own[id] = true
	}
	probeVols := map[string]string{} // volume -> mount point in the probe
	volStates := map[string]*agentv1.MigrationNameState{}
	for _, v := range params.GetVolumes() {
		st := &agentv1.MigrationNameState{Kind: "volume", Name: v.GetName(), Status: agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_FREE}
		res.Names = append(res.Names, st)
		cur, err := o.API.VolumeInspect(ctx, v.GetName(), client.VolumeInspectOptions{})
		switch {
		case cerrdefs.IsNotFound(err):
			continue
		case err != nil:
			return out, dockerFail("volume_inspect: "+v.GetName(), err)
		}
		volStates[v.GetName()] = st
		switch id := cur.Volume.Labels[LabelMigration]; {
		case !restore.SameVolume(cur.Volume.Driver, cur.Volume.Options, v):
			st.Status = agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_VOLUME_DIFFERS
		case id != "" && own[id]:
			st.Status, st.OwnMigrationId = agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_VOLUME_OWN, id
		default:
			probeVols[v.GetName()] = fmt.Sprintf("/probe/v%d", len(probeVols))
		}
	}

	// One probe: the host view, the bind paths, free space, the volumes' content.
	op.Progress("probe", -1)
	spec := &svcSpec{opID: op.ID(), caps: []string{"DAC_READ_SEARCH"}, mounts: []mount.Mount{hostRootMount()},
		req: &Request{Action: ActionProbe, HostView: true}, timeout: 5 * time.Minute}
	pathRule := map[string]string{}
	socket := ""
	if o.Scanner != nil {
		if scan, err := o.Scanner.Scan(ctx); err == nil {
			socket = restore.SocketSource(scan.Own)
		}
	}
	for _, b := range params.GetBindPaths() {
		// SYSTEM: on the fixed system list (stage 4); UNSUPPORTED: any other path the stage 10
		// rules refuse (protected, ':' or ',').
		if sys, _ := inventory.SystemPath(b, dockerRoot); sys {
			pathRule[b] = "system"
			continue
		}
		if restore.HostPathRefused(b, dockerRoot, socket) != "" {
			pathRule[b] = "unsupported"
			continue
		}
		spec.req.Paths = append(spec.req.Paths, b)
	}
	spec.req.Paths = append(spec.req.Paths, containerdRoot)
	statfs := []string{dockerRoot, containerdRoot}
	for _, s := range params.GetSpace() {
		if s.GetKind() == "bind" && pathRule[s.GetName()] == "" && !slices.Contains(statfs, s.GetName()) {
			statfs = append(statfs, s.GetName())
		}
	}
	spec.req.Statfs = statfs
	for _, v := range params.GetVolumes() {
		if at, ok := probeVols[v.GetName()]; ok {
			spec.mounts = append(spec.mounts, mount.Mount{Type: mount.TypeVolume, Source: v.GetName(), Target: at, ReadOnly: true,
				VolumeOptions: &mount.VolumeOptions{NoCopy: true}})
			spec.req.Empty = append(spec.req.Empty, at)
		}
	}
	hr, err := o.runHelper(ctx, op, spec)
	if err != nil {
		var fe *failErr
		if errors.As(err, &fe) {
			return out, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_HOST_VIEW, failureCode(fe.code))
		}
		return out, err
	}
	if hr.Error != "" {
		return out, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_HOST_VIEW, hr.Error)
	}
	view := hr.View
	if view == nil {
		view = &HostView{}
	}
	res.HostView = view.NetOK && view.SysOK
	for name, at := range probeVols {
		if empty, ok := hr.Empty[at]; ok && empty {
			volStates[name].Status = agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_VOLUME_EMPTY
		} else {
			volStates[name].Status = agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_VOLUME_NOT_EMPTY
		}
	}

	// Ports, networks, interfaces.
	res.Ports = portStates(params.GetPorts(), view, containers)
	busy := map[string]bool{}
	for _, c := range containers {
		if running(c) && c.NetworkSettings != nil {
			for n := range c.NetworkSettings.Networks {
				busy[n] = true
			}
		}
	}
	for _, n := range params.GetNetworks() {
		res.Networks = append(res.Networks, networkState(n, existing, view, busy))
	}
	if view.SysOK {
		res.Interfaces = candidateInterfaces(view.Interfaces)
	}

	// Images.
	op.Progress("images", -1)
	for _, ref := range params.GetImageRefs() {
		res.Images = append(res.Images, o.imageState(ctx, ref, containers))
	}

	// Bind folders.
	ownPaths := map[string]bool{}
	for _, p := range params.GetOwnPaths() {
		ownPaths[p] = true
	}
	for _, b := range params.GetBindPaths() {
		res.Paths = append(res.Paths, &agentv1.MigrationPathState{Path: b, Status: pathStatus(b, pathRule[b], hr.Paths, ownPaths)})
	}

	// Free space, grouped by filesystem.
	containerdExists := false
	if pi, ok := hr.Paths[containerdRoot]; ok && pi.Exists && pi.Dir {
		containerdExists = true
	}
	res.Filesystems = filesystems(params.GetSpace(), hr.Statfs, dockerRoot, containerdExists, pathRule)
	op.Logf(agentv1.LogLevel_LOG_LEVEL_INFO, "check: %d ports, %d networks, %d images, %d paths, host view %t",
		len(res.Ports), len(res.Networks), len(res.Images), len(res.Paths), res.HostView)
	return out, nil
}

// projectState: the stack key is taken when a container of that project (or that name) exists.
func projectState(key string, containers []container.InspectResponse) *agentv1.MigrationNameState {
	kind, name, _ := strings.Cut(key, ":")
	st := &agentv1.MigrationNameState{Kind: "project", Name: name, Status: agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_FREE}
	for _, c := range containers {
		var hit bool
		if kind == "compose" {
			hit = c.Config != nil && c.Config.Labels[inventory.LabelProject] == name
		} else {
			hit = ctrName(c) == name
		}
		if hit {
			st.Status = agentv1.MigrationNameStatus_MIGRATION_NAME_STATUS_TAKEN
		}
	}
	return st
}

func pathStatus(p, rule string, probed map[string]restore.PathInfo, own map[string]bool) agentv1.MigrationPathStatus {
	switch rule {
	case "system":
		return agentv1.MigrationPathStatus_MIGRATION_PATH_STATUS_SYSTEM
	case "unsupported":
		return agentv1.MigrationPathStatus_MIGRATION_PATH_STATUS_UNSUPPORTED
	}
	pi, ok := probed[p]
	switch {
	case !ok || pi.Error || pi.Symlink:
		return agentv1.MigrationPathStatus_MIGRATION_PATH_STATUS_UNSUPPORTED
	case !pi.Exists:
		return agentv1.MigrationPathStatus_MIGRATION_PATH_STATUS_ABSENT
	case !pi.Dir:
		return agentv1.MigrationPathStatus_MIGRATION_PATH_STATUS_FILE
	case pi.Empty:
		return agentv1.MigrationPathStatus_MIGRATION_PATH_STATUS_EMPTY
	case own[p]:
		return agentv1.MigrationPathStatus_MIGRATION_PATH_STATUS_OWN
	}
	return agentv1.MigrationPathStatus_MIGRATION_PATH_STATUS_NON_EMPTY
}

// filesystems groups the needs by filesystem (st_dev): volumes in DockerRootDir, a bind on
// its nearest existing parent, images in DockerRootDir or, when it exists and has less free
// space, /var/lib/containerd (agent design point 10). Unmeasured needs share one group.
func filesystems(items []*agentv1.MigrationSpaceItem, fs map[string]FSInfo, dockerRoot string, containerd bool,
	rule map[string]string) []*agentv1.MigrationFilesystem {
	imageAt := dockerRoot
	if c, d := fs[containerdRoot], fs[dockerRoot]; containerd && c.OK && (!d.OK || c.Free < d.Free) {
		imageAt = containerdRoot
	}
	type group struct {
		fs  *agentv1.MigrationFilesystem
		dev uint64
	}
	var groups []*group
	var unknown *agentv1.MigrationFilesystem
	for _, it := range items {
		at := dockerRoot
		switch it.GetKind() {
		case "bind":
			at = it.GetName()
		case "image":
			at = imageAt
		}
		key := it.GetKind() + ":" + it.GetName()
		info, ok := fs[at]
		if !ok || !info.OK || rule[at] != "" {
			if unknown == nil {
				unknown = &agentv1.MigrationFilesystem{}
			}
			unknown.Items = append(unknown.Items, key)
			unknown.NeedBytes += it.GetBytes()
			continue
		}
		var g *group
		for _, x := range groups {
			if x.dev == info.Dev {
				g = x
			}
		}
		if g == nil {
			g = &group{dev: info.Dev, fs: &agentv1.MigrationFilesystem{FreeBytes: info.Free, Measured: true}}
			groups = append(groups, g)
		}
		g.fs.Items = append(g.fs.Items, key)
		g.fs.NeedBytes += it.GetBytes()
	}
	var out []*agentv1.MigrationFilesystem
	for _, g := range groups {
		out = append(out, g.fs)
	}
	if unknown != nil {
		out = append(out, unknown)
	}
	return out
}

// imageState: present on this node, used by a container, pullable (GET /distribution/{name}/
// json: 200 pullable, 401/403/404 not pullable, 500 or a timeout unreachable; agent design
// point 14). The Engine API carries no registry credentials here, so a private image counts as
// not pullable and is copied.
func (o *Ops) imageState(ctx context.Context, ref string, containers []container.InspectResponse) *agentv1.MigrationImageState {
	st := &agentv1.MigrationImageState{Reference: ref}
	norm := normalizeRef(ref)
	im, err := o.API.ImageInspect(ctx, ref)
	if err == nil {
		st.Present, st.PresentImageId = true, im.InspectResponse.ID
		st.PresentRepoDigests = slices.Clone(im.InspectResponse.RepoDigests)
	}
	for _, c := range containers {
		if c.Config != nil && normalizeRef(c.Config.Image) == norm {
			st.UsedBy = append(st.UsedBy, ctrName(c))
		}
	}
	slices.Sort(st.UsedBy)
	dctx, cancel := context.WithTimeout(ctx, registryTimeout)
	defer cancel()
	d, err := o.API.DistributionInspect(dctx, ref, client.DistributionInspectOptions{})
	switch {
	case err == nil:
		st.Availability = agentv1.MigrationImageAvailability_MIGRATION_IMAGE_AVAILABILITY_PULLABLE
		st.RegistryDigest = d.Descriptor.Digest.String()
	case cerrdefs.IsUnauthorized(err), cerrdefs.IsPermissionDenied(err), cerrdefs.IsNotFound(err):
		st.Availability = agentv1.MigrationImageAvailability_MIGRATION_IMAGE_AVAILABILITY_NOT_PULLABLE
	default:
		st.Availability = agentv1.MigrationImageAvailability_MIGRATION_IMAGE_AVAILABILITY_REGISTRY_UNREACHABLE
	}
	return st
}
