package migration

import (
	"context"
	"fmt"
	"maps"
	"slices"
	"strconv"
	"strings"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/api/types/network"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/restore"
)

// migration.source.check (old node, read only): apparent sizes of the stack's volumes and
// binds (one probe container: volumes read-only, the host's / read-only), the networks its
// containers join as read at API 1.48 (ready for restore.network.create), the fixed
// addresses, the image facts and the node platform (agent design points 4, 10, 11, 14, 15).

// predefined networks are never migrated.
var predefinedNetworks = map[string]bool{"bridge": true, "host": true, "none": true, "default": true}

func validateSourceCheck(op *agentv1.Operation) error {
	p := op.GetMigrationSourceCheck()
	if p == nil {
		return invalid("migration.source.check parameters missing")
	}
	if !restore.StackKeyPattern.MatchString(p.GetStackKey()) || len(p.GetStackId()) > 128 {
		return invalid("invalid stack key")
	}
	if len(p.GetVolumes()) > maxNames || len(p.GetBinds()) > maxNames {
		return invalid("too many items")
	}
	for _, v := range p.GetVolumes() {
		if !restore.ObjectNamePattern.MatchString(v) {
			return invalid("invalid volume name")
		}
	}
	for _, b := range p.GetBinds() {
		if !isAbsClean(b) || b == "/" || strings.ContainsRune(b, 0) {
			return invalid("invalid bind path")
		}
	}
	return nil
}

// platformOf maps the Engine's Architecture (uname -m, Engine API SystemInfo) to the names
// images use (agent design point 11).
func platformOf(info client.SystemInfoResult) string {
	osName := info.Info.OSType
	if osName == "" {
		osName = "linux"
	}
	arch := info.Info.Architecture
	switch arch {
	case "x86_64", "amd64":
		arch = "amd64"
	case "aarch64", "arm64":
		arch = "arm64"
	case "armv7l", "armv7":
		arch = "arm/v7"
	case "armv6l":
		arch = "arm/v6"
	case "i386", "i686":
		arch = "386"
	}
	return osName + "/" + arch
}

// apiAtLeast compares the negotiated API version with v ("1.47").
func apiAtLeast(have, v string) bool {
	parse := func(s string) (int, int) {
		a, b, _ := strings.Cut(s, ".")
		x, _ := strconv.Atoi(a)
		y, _ := strconv.Atoi(b)
		return x, y
	}
	h1, h2 := parse(have)
	w1, w2 := parse(v)
	return h1 > w1 || h1 == w1 && h2 >= w2
}

func runSourceCheck(ctx context.Context, o *Ops, op *restore.Op, p *agentv1.Operation) (*agentv1.OperationResult, error) {
	params := p.GetMigrationSourceCheck()
	res := &agentv1.MigrationSourceCheckResult{}
	out := &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_MigrationSourceCheck{MigrationSourceCheck: res}}
	op.Progress("scan", -1)
	scan, err := o.Scanner.Scan(ctx)
	if err != nil {
		return out, dockerFail("scan", err)
	}
	st := stackFor(scan, params.GetStackKey())
	if st == nil {
		return out, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_STACK_UNKNOWN, params.GetStackKey())
	}
	info, err := o.API.Info(ctx, client.InfoOptions{})
	if err != nil {
		return out, dockerFail("info", err)
	}
	res.Platform = platformOf(info)

	// Every item belongs to the stack (the BackupParams rule).
	vols, binds := map[string]bool{}, map[string]bool{}
	for _, c := range st.Containers {
		for _, m := range c.Inspect.Mounts {
			switch m.Type {
			case mount.TypeVolume:
				vols[m.Name] = true
			case mount.TypeBind:
				binds[m.Source] = true
			}
		}
		if hc := c.Inspect.HostConfig; hc != nil && hc.NetworkMode.IsHost() {
			res.HostNetworkContainers = append(res.HostNetworkContainers, c.Name)
		}
	}
	for _, v := range params.GetVolumes() {
		if !vols[v] {
			return out, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_NOT_IN_STACK, "volume: "+v)
		}
	}
	for _, b := range params.GetBinds() {
		if !binds[b] {
			return out, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_NOT_IN_STACK, "bind: "+b)
		}
	}

	op.Progress("networks", -1)
	if err := o.sourceNetworks(ctx, scan, st, res); err != nil {
		return out, err
	}
	op.Progress("images", -1)
	if err := o.sourceImages(ctx, st, res); err != nil {
		return out, err
	}

	op.Progress("sizes", -1)
	if len(params.GetVolumes())+len(params.GetBinds()) > 0 {
		spec := &svcSpec{opID: op.ID(), caps: []string{"DAC_READ_SEARCH"}, mounts: []mount.Mount{hostRootMount()},
			req: &Request{Action: ActionProbe}, timeout: bounded(params.GetTimeoutS(), defaultSourceCheck, maxSourceCheck)}
		for i, v := range params.GetVolumes() {
			at := fmt.Sprintf("/probe/v%d", i)
			spec.mounts = append(spec.mounts, mount.Mount{Type: mount.TypeVolume, Source: v, Target: at, ReadOnly: true,
				VolumeOptions: &mount.VolumeOptions{NoCopy: true}})
			spec.req.Sizes = append(spec.req.Sizes, SizeItem{Key: "v:" + v, Path: at})
		}
		for _, b := range params.GetBinds() {
			spec.req.Sizes = append(spec.req.Sizes, SizeItem{Key: "b:" + b, Path: b, Host: true})
		}
		hr, err := o.runHelper(ctx, op, spec)
		if err != nil {
			return out, err
		}
		if hr.Error != "" {
			return out, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_HELPER, hr.Error)
		}
		for _, v := range params.GetVolumes() {
			s := hr.Sizes["v:"+v]
			res.Items = append(res.Items, &agentv1.MigrationItemSize{Kind: agentv1.RestoreItemKind_RESTORE_ITEM_KIND_VOLUME,
				Name: v, Bytes: s.Bytes, Files: s.Files, Measured: s.Measured})
		}
		for _, b := range params.GetBinds() {
			s := hr.Sizes["b:"+b]
			res.Items = append(res.Items, &agentv1.MigrationItemSize{Kind: agentv1.RestoreItemKind_RESTORE_ITEM_KIND_BIND,
				Name: b, Bytes: s.Bytes, Files: s.Files, Measured: s.Measured, IsFile: s.IsFile})
		}
	}
	op.Logf(agentv1.LogLevel_LOG_LEVEL_INFO, "source check: %d items, %d networks, %d images, platform %s",
		len(res.Items), len(res.Networks), len(res.Images), res.Platform)
	return out, nil
}

// hostRootMount is the host's root directory, read-only, for the probe.
func hostRootMount() mount.Mount {
	return mount.Mount{Type: mount.TypeBind, Source: "/", Target: restore.HostRoot, ReadOnly: true}
}

// networkSpec turns a network inspect into the parameters of restore.network.create.
func networkSpec(n network.Inspect, withIPv4 bool) *agentv1.RestoreNetworkCreateParams {
	p := &agentv1.RestoreNetworkCreateParams{Name: n.Name, Driver: n.Driver, Options: maps.Clone(n.Options),
		Labels: maps.Clone(n.Labels), Internal: n.Internal, Attachable: n.Attachable, EnableIpv6: n.EnableIPv6}
	if n.IPAM.Driver != "" && n.IPAM.Driver != "default" {
		p.IpamDriver = n.IPAM.Driver
	}
	if withIPv4 {
		v4 := n.EnableIPv4
		p.EnableIpv4 = &v4
	}
	for _, c := range n.IPAM.Config {
		pool := &agentv1.IpamPool{}
		if c.Subnet.IsValid() {
			pool.Subnet = c.Subnet.String()
		}
		if c.Gateway.IsValid() {
			pool.Gateway = c.Gateway.String()
		}
		if c.IPRange.IsValid() {
			pool.IpRange = c.IPRange.String()
		}
		for k, a := range c.AuxAddress {
			if pool.AuxAddresses == nil {
				pool.AuxAddresses = map[string]string{}
			}
			pool.AuxAddresses[k] = a.String()
		}
		if pool.Subnet != "" {
			p.Ipam = append(p.Ipam, pool)
		}
	}
	return p
}

func (o *Ops) sourceNetworks(ctx context.Context, scan *inventory.Scan, st *inventory.Stack, res *agentv1.MigrationSourceCheckResult) error {
	project := ""
	if c := firstCompose(st); c != nil {
		project = c.GetProject()
	}
	users := map[string][]string{}
	var names []string
	for _, c := range st.Containers {
		ns := c.Inspect.NetworkSettings
		if ns == nil {
			continue
		}
		for name, ep := range ns.Networks {
			if predefinedNetworks[name] {
				continue
			}
			if _, ok := users[name]; !ok {
				names = append(names, name)
			}
			users[name] = append(users[name], c.Name)
			if ep != nil && ep.IPAMConfig != nil {
				fa := &agentv1.MigrationFixedAddress{Container: c.Name, Network: name}
				if a := ep.IPAMConfig.IPv4Address; a.IsValid() {
					fa.Ipv4 = a.String()
				}
				if a := ep.IPAMConfig.IPv6Address; a.IsValid() {
					fa.Ipv6 = a.String()
				}
				if fa.Ipv4 != "" || fa.Ipv6 != "" {
					res.FixedAddresses = append(res.FixedAddresses, fa)
				}
			}
		}
	}
	slices.Sort(names)
	// EnableIPv4 as read at API 1.48 (the minimum Engine, 28.0.4; P25), unset below it.
	withIPv4 := apiAtLeast(scan.APIVersion, "1.48")
	for _, name := range names {
		n, err := o.API.NetworkInspect(ctx, name, client.NetworkInspectOptions{})
		if err != nil {
			return dockerFail("network_inspect: "+name, err)
		}
		cs := users[name]
		slices.Sort(cs)
		external := project == "" || n.Network.Labels[inventory.LabelProject] != project
		res.Networks = append(res.Networks, &agentv1.MigrationNetwork{Spec: networkSpec(n.Network, withIPv4),
			External: external, Containers: cs})
	}
	slices.SortFunc(res.FixedAddresses, func(a, b *agentv1.MigrationFixedAddress) int {
		return strings.Compare(a.GetContainer()+"/"+a.GetNetwork(), b.GetContainer()+"/"+b.GetNetwork())
	})
	return nil
}

func firstCompose(st *inventory.Stack) *agentv1.ComposeLabels {
	for _, c := range st.Containers {
		if c.Compose != nil {
			return c.Compose
		}
	}
	return nil
}

func (o *Ops) sourceImages(ctx context.Context, st *inventory.Stack, res *agentv1.MigrationSourceCheckResult) error {
	users := map[string][]*inventory.Container{}
	var refs []string
	for _, c := range st.Containers {
		if c.Inspect.Config == nil || c.Inspect.Config.Image == "" {
			continue
		}
		ref := c.Inspect.Config.Image
		if _, ok := users[ref]; !ok {
			refs = append(refs, ref)
		}
		users[ref] = append(users[ref], c)
	}
	slices.Sort(refs)
	for _, ref := range refs {
		f := &agentv1.MigrationImageFact{Reference: ref}
		for _, c := range users[ref] {
			f.Containers = append(f.Containers, c.Name)
		}
		im, err := o.API.ImageInspect(ctx, ref)
		switch {
		case cerrdefs.IsNotFound(err):
			// The reference names no image any more: nothing to export (the central decides).
		case err != nil:
			return dockerFail("image_inspect", err)
		default:
			i := im.InspectResponse
			f.ImageId, f.RepoDigests, f.SizeBytes = i.ID, slices.Clone(i.RepoDigests), i.Size
			f.Os, f.Architecture, f.Variant = i.Os, i.Architecture, i.Variant
			f.Origin = inventory.ImageOrigin(i.Identity)
			f.MatchesContainers = true
			for _, c := range users[ref] {
				if c.Inspect.Image != i.ID {
					f.MatchesContainers = false
				}
			}
		}
		res.Images = append(res.Images, f)
	}
	return nil
}

// containersOf lists every container of the node, inspected (Ferryway's own included).
func (o *Ops) allContainers(ctx context.Context) ([]container.InspectResponse, error) {
	list, err := o.API.ContainerList(ctx, client.ContainerListOptions{All: true})
	if err != nil {
		return nil, dockerFail("container_list", err)
	}
	var out []container.InspectResponse
	for _, it := range list.Items {
		c, err := o.API.ContainerInspect(ctx, it.ID, client.ContainerInspectOptions{})
		if cerrdefs.IsNotFound(err) {
			continue
		}
		if err != nil {
			return nil, dockerFail("container_inspect", err)
		}
		out = append(out, c.Container)
	}
	return out, nil
}

func ctrName(c container.InspectResponse) string { return strings.TrimPrefix(c.Name, "/") }

func running(c container.InspectResponse) bool {
	return c.State != nil && (c.State.Running || c.State.Restarting || c.State.Paused)
}
