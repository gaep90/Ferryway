package restore

import (
	"encoding/json"
	"slices"
	"sort"
	"strings"

	"github.com/moby/moby/api/types/mount"
)

// Host-access rule of a recreate (docs/dev/stage10-design.md, resolved point 24). The
// definition of a recreate comes from the copy's metadata snapshot, which the central
// writes: a compromised central could put any container settings there. The agent never
// grants, through a recreate, what amounts to root on the node (specification: no shell
// on nodes, no free commands chosen by the central): privileged mode, capabilities
// outside the Engine's default set, devices, the host's PID, IPC or user namespace,
// unconfined security profiles, the Docker socket, and read-write binds of protected
// paths. The same rule reads the Docker description and the Compose project model.

// defaultCaps is the Engine's default capability set: adding one of them changes nothing
// (Docker documentation, "Runtime privilege and Linux capabilities").
var defaultCaps = map[string]bool{"AUDIT_WRITE": true, "CHOWN": true, "DAC_OVERRIDE": true, "FOWNER": true, "FSETID": true,
	"KILL": true, "MKNOD": true, "NET_BIND_SERVICE": true, "NET_RAW": true, "SETFCAP": true, "SETGID": true, "SETPCAP": true,
	"SETUID": true, "SYS_CHROOT": true}

// hostAccess is the part of a container's settings the rule reads.
type hostAccess struct {
	Privileged        bool
	CapAdd            []string
	Devices           int
	DeviceCgroupRules int
	PidMode           string
	IpcMode           string
	UsernsMode        string
	SecurityOpt       []string
}

// refused names the refused settings (names only, never values).
func (a hostAccess) refused() []string {
	var out []string
	if a.Privileged {
		out = append(out, "privileged")
	}
	for _, c := range a.CapAdd {
		c = strings.TrimPrefix(strings.ToUpper(c), "CAP_")
		if !defaultCaps[c] {
			out = append(out, "cap_add "+c)
		}
	}
	if a.Devices > 0 {
		out = append(out, "devices")
	}
	if a.DeviceCgroupRules > 0 {
		out = append(out, "device_cgroup_rules")
	}
	for k, v := range map[string]string{"pid": a.PidMode, "ipc": a.IpcMode, "userns": a.UsernsMode} {
		if v == "host" {
			out = append(out, k+" host")
		}
	}
	for _, o := range a.SecurityOpt {
		k, v, ok := strings.Cut(o, "=")
		if !ok {
			k, v, _ = strings.Cut(o, ":")
		}
		switch {
		case k == "seccomp" && v == "unconfined", k == "apparmor" && v == "unconfined", k == "label" && v == "disable",
			k == "systempaths" && v == "unconfined":
			out = append(out, "security_opt "+k+"="+v)
		}
	}
	sort.Strings(out)
	return out
}

// hostUse is one host path a recreated container would get.
type hostUse struct {
	owner    string // container or service
	path     string
	readOnly bool
	device   bool // device of a bind-backed volume (always read-write)
}

// descHostAccess reads the rule's settings and host paths of a described container.
// Volumes are named volumes (their devices are read by the caller); a volume mount with
// driver options would create one on the fly: its device is a host path too.
func descHostAccess(c *DescContainer) (hostAccess, []hostUse) {
	hc := c.HostConfig
	a := hostAccess{Privileged: hc.Privileged, CapAdd: hc.CapAdd, Devices: len(hc.Devices),
		DeviceCgroupRules: len(hc.DeviceCgroupRules), PidMode: string(hc.PidMode), IpcMode: string(hc.IpcMode),
		UsernsMode: string(hc.UsernsMode), SecurityOpt: hc.SecurityOpt}
	var uses []hostUse
	for _, b := range hc.Binds {
		parts := strings.Split(b, ":")
		if len(parts) < 2 || !strings.HasPrefix(parts[0], "/") {
			continue
		}
		ro := len(parts) > 2 && slices.Contains(strings.Split(parts[2], ","), "ro")
		uses = append(uses, hostUse{owner: c.Name, path: parts[0], readOnly: ro})
	}
	for _, m := range hc.Mounts {
		switch m.Type {
		case mount.TypeBind:
			uses = append(uses, hostUse{owner: c.Name, path: m.Source, readOnly: m.ReadOnly})
		case mount.TypeVolume:
			if m.VolumeOptions != nil && m.VolumeOptions.DriverConfig != nil {
				dc := m.VolumeOptions.DriverConfig
				if dev := bindDevice(dc.Name, dc.Options); dev != "" {
					uses = append(uses, hostUse{owner: c.Name, path: dev, device: true})
				} else if dc.Options["device"] != "" && !networkVolumeType(dc.Options["type"]) {
					a.Devices++ // a block device mounted by the local driver
				}
			}
		}
	}
	return a, uses
}

// checkUses applies the path rule to every host use and returns the refused ones as
// "<owner>: <reason> <path>".
func checkUses(uses []hostUse, dockerRoot, socket string) []string {
	var out []string
	for _, u := range uses {
		if why := bindRefused(u.path, u.readOnly && !u.device, dockerRoot, socket); why != "" {
			out = append(out, u.owner+": "+why+" "+u.path)
		}
	}
	return out
}

// composeModelJSON is the part of "config --format json" read here (Compose 5.8.0
// output, checked on this host: services.*.privileged, cap_add, devices as objects,
// device_cgroup_rules, pid, ipc, userns_mode, security_opt, volumes as objects with type,
// source, read_only; top-level volumes with name, external, driver, driver_opts).
type composeModelJSON struct {
	Services map[string]struct {
		Privileged        bool              `json:"privileged"`
		CapAdd            []string          `json:"cap_add"`
		Devices           []json.RawMessage `json:"devices"`
		DeviceCgroupRules []string          `json:"device_cgroup_rules"`
		Pid               string            `json:"pid"`
		Ipc               string            `json:"ipc"`
		UsernsMode        string            `json:"userns_mode"`
		SecurityOpt       []string          `json:"security_opt"`
		Volumes           []struct {
			Type     string `json:"type"`
			Source   string `json:"source"`
			ReadOnly bool   `json:"read_only"`
		} `json:"volumes"`
	} `json:"services"`
	Volumes map[string]struct {
		Name       string            `json:"name"`
		External   bool              `json:"external"`
		Driver     string            `json:"driver"`
		DriverOpts map[string]string `json:"driver_opts"`
	} `json:"volumes"`
}

// parseComposeModel turns the project model into what the agent checks.
func parseComposeModel(b []byte) (*ComposeModel, error) {
	var m composeModelJSON
	if err := json.Unmarshal(b, &m); err != nil {
		return nil, err
	}
	out := &ComposeModel{}
	names := make([]string, 0, len(m.Services))
	for n := range m.Services {
		names = append(names, n)
	}
	sort.Strings(names)
	for _, n := range names {
		s := m.Services[n]
		a := hostAccess{Privileged: s.Privileged, CapAdd: s.CapAdd, Devices: len(s.Devices), DeviceCgroupRules: len(s.DeviceCgroupRules),
			PidMode: s.Pid, IpcMode: s.Ipc, UsernsMode: s.UsernsMode, SecurityOpt: s.SecurityOpt}
		for _, r := range a.refused() {
			out.Unsafe = append(out.Unsafe, n+": "+r)
		}
		for _, v := range s.Volumes {
			if v.Type == "bind" {
				out.Binds = append(out.Binds, ComposeBind{Service: n, Source: v.Source, ReadOnly: v.ReadOnly})
			}
		}
	}
	vols := make([]string, 0, len(m.Volumes))
	for k := range m.Volumes {
		vols = append(vols, k)
	}
	sort.Strings(vols)
	for _, k := range vols {
		v := m.Volumes[k]
		cv := ComposeVol{Name: v.Name, External: v.External}
		if cv.Name == "" {
			cv.Name = k
		}
		if !v.External {
			if dev := bindDevice(v.Driver, v.DriverOpts); dev != "" {
				cv.Device = dev
			} else if driverName(v.Driver) == "local" && v.DriverOpts["device"] != "" && !networkVolumeType(v.DriverOpts["type"]) {
				out.Unsafe = append(out.Unsafe, "volume "+k+": device")
			}
		}
		out.Volumes = append(out.Volumes, cv)
	}
	return out, nil
}

// networkVolumeType: NFS and CIFS devices are remote shares, not host devices.
func networkVolumeType(t string) bool {
	switch strings.ToLower(t) {
	case "nfs", "nfs4", "cifs", "tmpfs":
		return true
	}
	return false
}
