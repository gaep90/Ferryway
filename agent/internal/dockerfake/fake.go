// Package dockerfake is an in-memory Docker Engine for unit tests: objects are
// stored as raw inspect JSON (decoded into the typed structs the same way the
// client module does) so tests exercise both the typed and the raw paths.
// Only invented values are used in tests (names "fw-…", RFC 5737 addresses).
package dockerfake

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"sync"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/network"
	"github.com/moby/moby/api/types/system"
	"github.com/moby/moby/api/types/volume"
	"github.com/moby/moby/client"
)

// Engine is a fake Docker Engine.
type Engine struct {
	mu         sync.Mutex
	containers []json.RawMessage
	volumes    []json.RawMessage
	networks   []json.RawMessage
	images     map[string]json.RawMessage
	SysInfo    system.Info
	APIVersion string
	// InspectErr, when set, is returned by ContainerInspect for that ID.
	InspectErr map[string]error
}

// New returns an empty engine at API 1.57.
func New() *Engine {
	return &Engine{images: map[string]json.RawMessage{}, APIVersion: "1.57", InspectErr: map[string]error{},
		SysInfo: system.Info{DockerRootDir: "/var/lib/docker", Driver: "overlayfs",
			DriverStatus: [][2]string{{"driver-type", "io.containerd.snapshotter.v1"}}}}
}

// AddContainer stores a container inspect document.
func (e *Engine) AddContainer(raw []byte) {
	e.mu.Lock()
	e.containers = append(e.containers, raw)
	e.mu.Unlock()
}

// RemoveContainer drops the container with that ID (removed by hand, or recreated).
func (e *Engine) RemoveContainer(id string) {
	e.mu.Lock()
	e.containers = slices.DeleteFunc(e.containers, func(c json.RawMessage) bool { return field(c, "Id") == id })
	e.mu.Unlock()
}

// AddVolume stores a volume inspect document.
func (e *Engine) AddVolume(raw []byte) {
	e.mu.Lock()
	e.volumes = append(e.volumes, raw)
	e.mu.Unlock()
}

// AddNetwork stores a network inspect document.
func (e *Engine) AddNetwork(raw []byte) {
	e.mu.Lock()
	e.networks = append(e.networks, raw)
	e.mu.Unlock()
}

// AddImage stores an image inspect document under its Id.
func (e *Engine) AddImage(raw []byte) {
	var im struct{ Id string }
	_ = json.Unmarshal(raw, &im)
	e.mu.Lock()
	e.images[im.Id] = raw
	e.mu.Unlock()
}

// Remove deletes the container, volume or network whose Id or Name is given.
func (e *Engine) Remove(ref string) {
	e.mu.Lock()
	defer e.mu.Unlock()
	is := func(raw json.RawMessage) bool {
		return field(raw, "Id") == ref || strings.TrimPrefix(field(raw, "Name"), "/") == ref
	}
	e.containers = slices.DeleteFunc(e.containers, is)
	e.volumes = slices.DeleteFunc(e.volumes, is)
	e.networks = slices.DeleteFunc(e.networks, is)
}

func notFound(kind, id string) error {
	return fmt.Errorf("no such %s: %s: %w", kind, id, cerrdefs.ErrNotFound)
}

func field(raw json.RawMessage, k string) string {
	var m map[string]any
	_ = json.Unmarshal(raw, &m)
	s, _ := m[k].(string)
	return s
}

// ContainerList implements the client call (all containers).
func (e *Engine) ContainerList(context.Context, client.ContainerListOptions) (client.ContainerListResult, error) {
	e.mu.Lock()
	defer e.mu.Unlock()
	var out client.ContainerListResult
	for _, c := range e.containers {
		out.Items = append(out.Items, container.Summary{ID: field(c, "Id"), Names: []string{field(c, "Name")}})
	}
	return out, nil
}

// ContainerInspect finds a container by ID, ID prefix or name.
func (e *Engine) ContainerInspect(_ context.Context, id string, _ client.ContainerInspectOptions) (client.ContainerInspectResult, error) {
	e.mu.Lock()
	defer e.mu.Unlock()
	if err := e.InspectErr[id]; err != nil {
		return client.ContainerInspectResult{}, err
	}
	for _, c := range e.containers {
		cid, name := field(c, "Id"), strings.TrimPrefix(field(c, "Name"), "/")
		if cid == id || name == id || (len(id) >= 12 && strings.HasPrefix(cid, id)) {
			var r client.ContainerInspectResult
			if err := json.Unmarshal(c, &r.Container); err != nil {
				return r, err
			}
			r.Raw = slices.Clone(c)
			return r, nil
		}
	}
	return client.ContainerInspectResult{}, notFound("container", id)
}

// VolumeList implements the client call.
func (e *Engine) VolumeList(context.Context, client.VolumeListOptions) (client.VolumeListResult, error) {
	e.mu.Lock()
	defer e.mu.Unlock()
	var out client.VolumeListResult
	for _, v := range e.volumes {
		var vol volume.Volume
		if err := json.Unmarshal(v, &vol); err != nil {
			return out, err
		}
		out.Items = append(out.Items, vol)
	}
	return out, nil
}

// VolumeInspect implements the client call.
func (e *Engine) VolumeInspect(_ context.Context, id string, _ client.VolumeInspectOptions) (client.VolumeInspectResult, error) {
	e.mu.Lock()
	defer e.mu.Unlock()
	for _, v := range e.volumes {
		if field(v, "Name") == id {
			var r client.VolumeInspectResult
			err := json.Unmarshal(v, &r.Volume)
			r.Raw = slices.Clone(v)
			return r, err
		}
	}
	return client.VolumeInspectResult{}, notFound("volume", id)
}

// NetworkList implements the client call.
func (e *Engine) NetworkList(context.Context, client.NetworkListOptions) (client.NetworkListResult, error) {
	e.mu.Lock()
	defer e.mu.Unlock()
	var out client.NetworkListResult
	for _, n := range e.networks {
		var s network.Summary
		if err := json.Unmarshal(n, &s); err != nil {
			return out, err
		}
		out.Items = append(out.Items, s)
	}
	return out, nil
}

// NetworkInspect finds a network by ID or name.
func (e *Engine) NetworkInspect(_ context.Context, id string, _ client.NetworkInspectOptions) (client.NetworkInspectResult, error) {
	e.mu.Lock()
	defer e.mu.Unlock()
	for _, n := range e.networks {
		if field(n, "Id") == id || field(n, "Name") == id {
			var r client.NetworkInspectResult
			err := json.Unmarshal(n, &r.Network)
			r.Raw = slices.Clone(n)
			return r, err
		}
	}
	return client.NetworkInspectResult{}, notFound("network", id)
}

// ImageInspect implements the client call.
func (e *Engine) ImageInspect(_ context.Context, id string, _ ...client.ImageInspectOption) (client.ImageInspectResult, error) {
	e.mu.Lock()
	defer e.mu.Unlock()
	raw, ok := e.images[id]
	if !ok {
		return client.ImageInspectResult{}, notFound("image", id)
	}
	var r client.ImageInspectResult
	err := json.Unmarshal(raw, &r.InspectResponse)
	return r, err
}

// Info implements the client call.
func (e *Engine) Info(context.Context, client.InfoOptions) (client.SystemInfoResult, error) {
	return client.SystemInfoResult{Info: e.SysInfo}, nil
}

// ClientVersion returns the negotiated API version.
func (e *Engine) ClientVersion() string { return e.APIVersion }

// Mount is a container mount for Container.
type Mount struct {
	Type        string
	Name        string // volume name
	Source      string
	Destination string
	RW          bool
	Propagation string
}

// Container describes a container inspect document to build.
type Container struct {
	ID          string // 64 hex
	Name        string
	Image       string // image ID
	ImageRef    string // Config.Image
	Hostname    string // default: first 12 hex of ID
	Status      string // default running
	Created     string
	Labels      map[string]string
	Env         []string
	Cmd         []string
	Mounts      []Mount
	Binds       []string
	Networks    map[string][]string // network name -> aliases
	NetworkMode string
	PidMode     string
	VolumesFrom []string
	Restart     string
	MaxRetry    int
	Health      string
	Ports       map[string][][2]string // "80/tcp" -> [[hostIP, hostPort]]
	RestartCnt  int
	StartedAt   string
}

// JSON renders an inspect document shaped like the Engine's.
func (c Container) JSON() []byte {
	if c.Hostname == "" {
		c.Hostname = c.ID[:12]
	}
	if c.Status == "" {
		c.Status = "running"
	}
	if c.Created == "" {
		c.Created = "2026-12-01T10:00:00.123456789Z"
	}
	if c.Restart == "" {
		c.Restart = "no"
	}
	if c.NetworkMode == "" {
		c.NetworkMode = "bridge"
	}
	labels := map[string]string{}
	for k, v := range c.Labels {
		labels[k] = v
	}
	mounts := []any{}
	for _, m := range c.Mounts {
		mm := map[string]any{"Type": m.Type, "Source": m.Source, "Destination": m.Destination, "Mode": "", "RW": m.RW,
			"Propagation": m.Propagation}
		if m.Name != "" {
			mm["Name"], mm["Driver"] = m.Name, "local"
		}
		mounts = append(mounts, mm)
	}
	nets := map[string]any{}
	for n, aliases := range c.Networks {
		nets[n] = map[string]any{"IPAMConfig": nil, "Links": nil, "Aliases": aliases, "DriverOpts": nil,
			"NetworkID": "net-" + n, "EndpointID": "ep-" + c.ID[:8] + "-" + n, "Gateway": "192.0.2.1",
			"IPAddress": "192.0.2.10", "MacAddress": "02:42:c0:00:02:0a", "DNSNames": []string{c.Name, c.ID[:12]}}
	}
	ports := map[string]any{}
	for p, bs := range c.Ports {
		var list []any
		for _, b := range bs {
			list = append(list, map[string]any{"HostIp": b[0], "HostPort": b[1]})
		}
		ports[p] = list
	}
	state := map[string]any{"Status": c.Status, "Running": c.Status == "running", "Pid": 4242, "StartedAt": c.StartedAt}
	if c.Health != "" {
		state["Health"] = map[string]any{"Status": c.Health, "FailingStreak": 0, "Log": []any{}}
	}
	doc := map[string]any{
		"Id": c.ID, "Created": c.Created, "Path": "/bin/sh", "Args": []string{"-c", "sleep"},
		"State": state, "Image": c.Image, "ResolvConfPath": "/var/lib/docker/containers/" + c.ID + "/resolv.conf",
		"HostnamePath": "/var/lib/docker/containers/" + c.ID + "/hostname", "LogPath": "/var/lib/docker/containers/" + c.ID + "/log",
		"Name": "/" + c.Name, "RestartCount": c.RestartCnt, "Driver": "overlayfs", "Platform": "linux",
		"HostConfig": map[string]any{
			"Binds": c.Binds, "NetworkMode": c.NetworkMode, "PidMode": c.PidMode, "IpcMode": "private",
			"VolumesFrom": c.VolumesFrom, "PortBindings": ports,
			"RestartPolicy": map[string]any{"Name": c.Restart, "MaximumRetryCount": c.MaxRetry},
			"Memory":        int64(1) << 40, "LogConfig": map[string]any{"Type": "json-file", "Config": map[string]string{}},
		},
		"Mounts": mounts,
		"Config": map[string]any{"Hostname": c.Hostname, "Image": c.ImageRef, "Env": c.Env, "Cmd": c.Cmd, "Labels": labels},
		"NetworkSettings": map[string]any{"SandboxID": "sb-" + c.ID[:8], "SandboxKey": "/var/run/docker/netns/x",
			"Ports": ports, "Networks": nets},
		"GraphDriver": map[string]any{"Name": "overlay2"},
	}
	b, err := json.Marshal(doc)
	if err != nil {
		panic(err)
	}
	return b
}

// ID returns a deterministic 64-hex container ID for a seed.
func ID(seed string) string {
	h := fmt.Sprintf("%x", seed)
	for len(h) < 64 {
		h += "0123456789abcdef"
	}
	return h[:64]
}

// Volume renders a volume inspect document.
func Volume(name, driver string, opts, labels map[string]string) []byte {
	b, _ := json.Marshal(map[string]any{"Name": name, "Driver": driver, "Options": opts, "Labels": labels, "Scope": "local",
		"CreatedAt": "2026-12-01T09:00:00Z", "Mountpoint": "/var/lib/docker/volumes/" + name + "/_data"})
	return b
}

// Network renders a network inspect document.
func Network(id, name, driver string, labels, opts map[string]string, ipam []map[string]string) []byte {
	b, _ := json.Marshal(map[string]any{"Id": id, "Name": name, "Driver": driver, "Scope": "local", "Internal": false,
		"Attachable": false, "EnableIPv6": false, "Labels": labels, "Options": opts, "Created": "2026-12-01T09:00:00Z",
		"IPAM":       map[string]any{"Driver": "default", "Config": ipam},
		"Containers": map[string]any{"x": map[string]any{"Name": "fw-other"}}})
	return b
}
