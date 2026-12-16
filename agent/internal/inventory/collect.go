package inventory

import (
	"context"
	"fmt"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/image"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/api/types/network"
	"github.com/moby/moby/api/types/volume"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/dockerx"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// Result is a complete inventory before it is split into chunks.
type Result struct {
	TakenAt  time.Time
	Host     *agentv1.InventoryHost
	Stacks   []*agentv1.InvStack
	Volumes  []*agentv1.InvVolume
	Networks []*agentv1.InvNetwork
	Images   []*agentv1.InvImage
	Excluded uint32
	Warnings []string
}

// Collector builds the inventory.
type Collector struct {
	Scanner *Scanner
	Now     func() time.Time
}

func (c *Collector) api() API { return c.Scanner.API }

// Collect reads the node. Objects removed while it runs are skipped.
func (c *Collector) Collect(ctx context.Context) (*Result, error) {
	now := time.Now
	if c.Now != nil {
		now = c.Now
	}
	res := &Result{TakenAt: now()}
	info, err := c.api().Info(ctx, client.InfoOptions{})
	if err != nil {
		return nil, fmt.Errorf("docker info: %w", err)
	}
	scan, err := c.Scanner.Scan(ctx)
	if err != nil {
		return nil, err
	}
	res.Host = &agentv1.InventoryHost{
		DockerRootDir: info.Info.DockerRootDir,
		ImageStore:    imageStore(info.Info.Driver, info.Info.DriverStatus),
		ApiVersion:    scan.APIVersion,
	}
	if dockerx.APIBelowMinimum(scan.APIVersion) {
		res.Warnings = append(res.Warnings, WarnAPIBelowMinimum)
	}
	res.Warnings = append(res.Warnings, scan.Warnings...)
	res.Excluded = uint32(scan.Excluded)

	imageIDs := map[string]bool{}
	for _, st := range scan.Stacks {
		is := &agentv1.InvStack{Key: st.Key, Kind: st.Kind, Name: st.Name}
		for _, ct := range st.Containers {
			is.Containers = append(is.Containers, ConvertContainer(ct, scan.IDNames, info.Info.DockerRootDir))
			if ct.Inspect.Image != "" {
				imageIDs[ct.Inspect.Image] = true
			}
		}
		res.Stacks = append(res.Stacks, is)
	}
	if res.Volumes, err = c.volumes(ctx, res); err != nil {
		return nil, err
	}
	if res.Networks, err = c.networks(ctx, res); err != nil {
		return nil, err
	}
	ids := make([]string, 0, len(imageIDs))
	for id := range imageIDs {
		ids = append(ids, id)
	}
	slices.Sort(ids)
	for _, id := range ids {
		r, err := c.api().ImageInspect(ctx, id)
		if err != nil {
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			if !cerrdefs.IsNotFound(err) {
				res.Warnings = append(res.Warnings, WarnInspectFailed+":image:"+shortID(strings.TrimPrefix(id, "sha256:")))
			}
			continue
		}
		res.Images = append(res.Images, ConvertImage(r.InspectResponse))
	}
	return res, nil
}

func (c *Collector) volumes(ctx context.Context, res *Result) ([]*agentv1.InvVolume, error) {
	list, err := c.api().VolumeList(ctx, client.VolumeListOptions{})
	if err != nil {
		return nil, fmt.Errorf("list volumes: %w", err)
	}
	var out []*agentv1.InvVolume
	for _, v := range list.Items {
		r, err := c.api().VolumeInspect(ctx, v.Name, client.VolumeInspectOptions{})
		if err != nil {
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			if !cerrdefs.IsNotFound(err) {
				res.Warnings = append(res.Warnings, WarnInspectFailed+":volume:"+v.Name)
			}
			continue
		}
		out = append(out, ConvertVolume(r.Volume))
	}
	slices.SortFunc(out, func(a, b *agentv1.InvVolume) int { return strings.Compare(a.Name, b.Name) })
	return out, nil
}

func (c *Collector) networks(ctx context.Context, res *Result) ([]*agentv1.InvNetwork, error) {
	list, err := c.api().NetworkList(ctx, client.NetworkListOptions{})
	if err != nil {
		return nil, fmt.Errorf("list networks: %w", err)
	}
	var out []*agentv1.InvNetwork
	for _, n := range list.Items {
		r, err := c.api().NetworkInspect(ctx, n.ID, client.NetworkInspectOptions{})
		if err != nil {
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			if !cerrdefs.IsNotFound(err) {
				res.Warnings = append(res.Warnings, WarnInspectFailed+":network:"+n.Name)
			}
			continue
		}
		out = append(out, ConvertNetwork(r.Network.Network))
	}
	slices.SortFunc(out, func(a, b *agentv1.InvNetwork) int { return strings.Compare(a.Name, b.Name) })
	return out, nil
}

// imageStore is "containerd" when DriverStatus reports the containerd
// snapshotter (K8), else the graph driver name.
func imageStore(driver string, status [][2]string) string {
	for _, kv := range status {
		if kv[0] == "driver-type" && kv[1] == "io.containerd.snapshotter.v1" {
			return "containerd"
		}
	}
	return driver
}

// ConvertContainer builds the inventory entry of a container. Only Compose
// labels are sent; env, other labels and commands stay out.
func ConvertContainer(c *Container, idNames map[string]string, dockerRoot string) *agentv1.InvContainer {
	in := c.Inspect
	out := &agentv1.InvContainer{
		Id:      in.ID,
		Name:    c.Name,
		ImageId: in.Image,
		Compose: c.Compose,
	}
	if !c.Created.IsZero() {
		out.CreatedUnixMs = c.Created.UnixMilli()
	}
	if in.Config != nil {
		out.ImageRef = in.Config.Image
	}
	if in.State != nil {
		out.State = string(in.State.Status)
		if in.State.Health != nil {
			out.Health = string(in.State.Health.Status)
		}
	}
	if hc := in.HostConfig; hc != nil {
		out.RestartPolicy = string(hc.RestartPolicy.Name)
		if hc.RestartPolicy.MaximumRetryCount > 0 {
			out.RestartMaxRetries = uint32(hc.RestartPolicy.MaximumRetryCount)
		}
		out.NetworkMode = RewriteContainerRef(string(hc.NetworkMode), idNames)
		out.Ports = convertPorts(hc.PortBindings)
	}
	for _, m := range in.Mounts {
		im := &agentv1.InvMount{
			Destination: m.Destination,
			ReadOnly:    !m.RW,
			Propagation: string(m.Propagation),
		}
		switch m.Type {
		case mount.TypeBind:
			im.Type = agentv1.MountType_MOUNT_TYPE_BIND
			im.Source = filepath.Clean(m.Source)
			im.SystemPath, im.SystemReason = SystemPath(m.Source, dockerRoot)
		case mount.TypeVolume:
			im.Type = agentv1.MountType_MOUNT_TYPE_VOLUME
			im.Source = m.Name
		case mount.TypeTmpfs:
			im.Type = agentv1.MountType_MOUNT_TYPE_TMPFS
		default:
			im.Type = agentv1.MountType_MOUNT_TYPE_OTHER
		}
		out.Mounts = append(out.Mounts, im)
	}
	slices.SortStableFunc(out.Mounts, func(a, b *agentv1.InvMount) int { return strings.Compare(a.Destination, b.Destination) })
	if in.NetworkSettings != nil {
		for name := range in.NetworkSettings.Networks {
			out.Networks = append(out.Networks, name)
		}
		slices.Sort(out.Networks)
	}
	return out
}

// RewriteContainerRef rewrites "container:<id>" to "container:<name>" when the ID
// (full or 12-hex prefix) belongs to a known container.
func RewriteContainerRef(v string, idNames map[string]string) string {
	ref, ok := strings.CutPrefix(v, "container:")
	if !ok {
		return v
	}
	if n := NameForID(ref, idNames); n != "" {
		return "container:" + n
	}
	return v
}

// NameForID returns the name of the container whose ID is id or starts with a
// 12-or-more hex prefix id; "" when unknown.
func NameForID(id string, idNames map[string]string) string {
	if n, ok := idNames[id]; ok {
		return n
	}
	if len(id) < 12 || !isHex(id) {
		return ""
	}
	for full, n := range idNames {
		if strings.HasPrefix(full, id) {
			return n
		}
	}
	return ""
}

func convertPorts(pm network.PortMap) []*agentv1.PublishedPort {
	var out []*agentv1.PublishedPort
	for port, bindings := range pm {
		for _, b := range bindings {
			pp := &agentv1.PublishedPort{ContainerPort: uint32(port.Num()), Protocol: string(port.Proto())}
			if b.HostIP.IsValid() {
				pp.HostIp = b.HostIP.String()
			}
			if n, err := strconv.ParseUint(b.HostPort, 10, 16); err == nil {
				pp.HostPort = uint32(n)
			}
			out = append(out, pp)
		}
	}
	slices.SortFunc(out, func(a, b *agentv1.PublishedPort) int {
		switch {
		case a.ContainerPort != b.ContainerPort:
			return int(a.ContainerPort) - int(b.ContainerPort)
		case a.Protocol != b.Protocol:
			return strings.Compare(a.Protocol, b.Protocol)
		case a.HostIp != b.HostIp:
			return strings.Compare(a.HostIp, b.HostIp)
		}
		return int(a.HostPort) - int(b.HostPort)
	})
	return out
}

var anonymousVolume = regexp.MustCompile(`^[0-9a-f]{64}$`)

// ConvertVolume builds the inventory entry of a volume. Options are never sent
// (K4: a CIFS password is readable there); only the kind and, for a bind-backed
// volume, the device path.
func ConvertVolume(v volume.Volume) *agentv1.InvVolume {
	out := &agentv1.InvVolume{
		Name:           v.Name,
		Driver:         v.Driver,
		Scope:          v.Scope,
		ComposeProject: v.Labels[LabelProject],
		ComposeVolume:  v.Labels[LabelVolume],
		Anonymous:      anonymousVolume.MatchString(v.Name),
	}
	if t, err := time.Parse(time.RFC3339Nano, v.CreatedAt); err == nil {
		out.CreatedUnixMs = t.UnixMilli()
	}
	out.Kind = VolumeKind(v.Driver, v.Options)
	if out.Kind == agentv1.VolumeKind_VOLUME_KIND_BIND_BACKED {
		out.BindDevice = v.Options["device"]
	}
	return out
}

// VolumeKind classifies a volume from its driver and Options.type / Options.o (K4).
func VolumeKind(driver string, opts map[string]string) agentv1.VolumeKind {
	if driver != "local" {
		return agentv1.VolumeKind_VOLUME_KIND_PLUGIN
	}
	switch strings.ToLower(opts["type"]) {
	case "nfs", "nfs4":
		return agentv1.VolumeKind_VOLUME_KIND_NFS
	case "cifs":
		return agentv1.VolumeKind_VOLUME_KIND_CIFS
	case "none":
		for _, o := range strings.Split(opts["o"], ",") {
			if o == "bind" || o == "rbind" {
				return agentv1.VolumeKind_VOLUME_KIND_BIND_BACKED
			}
		}
	}
	return agentv1.VolumeKind_VOLUME_KIND_LOCAL
}

// ConvertNetwork builds the inventory entry of a network. A gateway the engine
// does not report stays empty (K8).
func ConvertNetwork(n network.Network) *agentv1.InvNetwork {
	out := &agentv1.InvNetwork{
		Id:             n.ID,
		Name:           n.Name,
		Driver:         n.Driver,
		Scope:          n.Scope,
		Internal:       n.Internal,
		Attachable:     n.Attachable,
		EnableIpv6:     n.EnableIPv6,
		ComposeProject: n.Labels[LabelProject],
		ComposeNetwork: n.Labels[LabelNetwork],
		Parent:         n.Options["parent"],
	}
	for _, c := range n.IPAM.Config {
		p := &agentv1.IpamPool{}
		if c.Subnet.IsValid() {
			p.Subnet = c.Subnet.String()
		}
		if c.Gateway.IsValid() {
			p.Gateway = c.Gateway.String()
		}
		if c.IPRange.IsValid() {
			p.IpRange = c.IPRange.String()
		}
		for k, a := range c.AuxAddress {
			if a.IsValid() {
				if p.AuxAddresses == nil {
					p.AuxAddresses = map[string]string{}
				}
				p.AuxAddresses[k] = a.String()
			}
		}
		out.Ipam = append(out.Ipam, p)
	}
	return out
}

// ConvertImage builds the inventory entry of an image. Origin comes from
// Identity only (K5): Build → BUILT, else Pull → PULLED, else UNKNOWN.
func ConvertImage(im image.InspectResponse) *agentv1.InvImage {
	out := &agentv1.InvImage{
		Id:          im.ID,
		RepoTags:    slices.Clone(im.RepoTags),
		RepoDigests: slices.Clone(im.RepoDigests),
		Origin:      ImageOrigin(im.Identity),
		SizeBytes:   im.Size,
	}
	if t, err := time.Parse(time.RFC3339Nano, im.Created); err == nil {
		out.CreatedUnixMs = t.UnixMilli()
	}
	return out
}

// ImageOrigin maps image Identity (API >= 1.53) to an origin hint.
func ImageOrigin(id *image.Identity) agentv1.ImageOrigin {
	switch {
	case id == nil:
		return agentv1.ImageOrigin_IMAGE_ORIGIN_UNKNOWN
	case len(id.Build) > 0:
		return agentv1.ImageOrigin_IMAGE_ORIGIN_BUILT
	case len(id.Pull) > 0:
		return agentv1.ImageOrigin_IMAGE_ORIGIN_PULLED
	}
	return agentv1.ImageOrigin_IMAGE_ORIGIN_UNKNOWN
}

func isHex(s string) bool {
	for _, r := range s {
		if (r < '0' || r > '9') && (r < 'a' || r > 'f') {
			return false
		}
	}
	return true
}
