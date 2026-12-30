package selfupdate

import (
	"errors"
	"maps"
	"reflect"
	"slices"
	"strings"

	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/image"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/api/types/network"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/config"
	"ferryway/agent/internal/svc"
)

// LabelUpdate marks the new agent container and the updater with the operation id.
const LabelUpdate = "io.ferryway.agent-update"

// HelperCommand is the subcommand of the updater.
const HelperCommand = "update-helper"

const agentBinary = "/usr/local/bin/ferryway-agent"

var errNotCopyable = errors.New("the agent container cannot be copied")

// successor builds the new agent container: the old one's options with another image. What the
// old container only had from its image (img is the OLD image) is left to the new one.
func successor(old container.InspectResponse, img image.InspectResponse, r *record) (client.ContainerCreateOptions, error) {
	if old.Config == nil || old.HostConfig == nil || old.HostConfig.AutoRemove {
		return client.ContainerCreateOptions{}, errNotCopyable // --rm: stopping it would delete it
	}
	cfg := *old.Config
	cfg.Image = r.Image
	if strings.HasPrefix(old.ID, cfg.Hostname) {
		cfg.Hostname = "" // the default: the container's own id
	}
	cfg.Env = slices.DeleteFunc(slices.Clone(cfg.Env), func(kv string) bool {
		return strings.HasPrefix(kv, config.EnvEnrollToken+"=") // used once, a secret
	})
	cfg.Labels = maps.Clone(cfg.Labels)
	if cfg.Labels == nil {
		cfg.Labels = map[string]string{}
	}
	if img.Config != nil {
		d := img.Config
		cfg.Env = slices.DeleteFunc(cfg.Env, func(kv string) bool { return slices.Contains(d.Env, kv) })
		for k, v := range d.Labels {
			if k != svc.LabelFerryway && cfg.Labels[k] == v {
				delete(cfg.Labels, k)
			}
		}
		if slices.Equal(cfg.Entrypoint, d.Entrypoint) {
			cfg.Entrypoint = nil
			if slices.Equal(cfg.Cmd, d.Cmd) {
				cfg.Cmd = nil
			}
		}
		if cfg.User == d.User {
			cfg.User = ""
		}
		if cfg.WorkingDir == d.WorkingDir {
			cfg.WorkingDir = ""
		}
		if cfg.StopSignal == d.StopSignal {
			cfg.StopSignal = ""
		}
		if reflect.DeepEqual(cfg.Healthcheck, d.Healthcheck) {
			cfg.Healthcheck = nil
		}
		cfg.Volumes = maps.Clone(cfg.Volumes)
		for p := range d.Volumes {
			delete(cfg.Volumes, p)
		}
	}
	cfg.Labels[LabelUpdate] = r.OperationID

	hc := *old.HostConfig
	hc.RestartPolicy = r.Restart
	// An anonymous volume (the state, when no -v was given) is only in Mounts.
	hc.Mounts = slices.Clone(hc.Mounts)
	for _, m := range old.Mounts {
		if m.Type == mount.TypeVolume && !declared(old.HostConfig, m.Destination) {
			hc.Mounts = append(hc.Mounts, mount.Mount{Type: mount.TypeVolume, Source: m.Name, Target: m.Destination, ReadOnly: !m.RW})
		}
	}
	out := client.ContainerCreateOptions{Name: r.Name, Config: &cfg, HostConfig: &hc}
	if eps := endpoints(old); len(eps) > 0 {
		out.NetworkingConfig = &network.NetworkingConfig{EndpointsConfig: eps}
	}
	return out, nil
}

func declared(hc *container.HostConfig, target string) bool {
	for _, b := range hc.Binds {
		if p := strings.Split(b, ":"); len(p) > 1 && p[1] == target {
			return true
		}
	}
	return slices.ContainsFunc(hc.Mounts, func(m mount.Mount) bool { return m.Target == target })
}

// endpoints keeps the user's settings of each network (addresses, names), not the Engine's data.
func endpoints(old container.InspectResponse) map[string]*network.EndpointSettings {
	mode := string(old.HostConfig.NetworkMode)
	if old.NetworkSettings == nil || mode == "host" || mode == "none" || strings.HasPrefix(mode, "container:") {
		return nil
	}
	out := map[string]*network.EndpointSettings{}
	for name, ep := range old.NetworkSettings.Networks {
		if ep == nil || name == "bridge" {
			continue // the default network takes no settings
		}
		out[name] = &network.EndpointSettings{
			IPAMConfig: ep.IPAMConfig, Links: ep.Links, DriverOpts: ep.DriverOpts, GwPriority: ep.GwPriority,
			Aliases: slices.DeleteFunc(slices.Clone(ep.Aliases), func(a string) bool { return strings.HasPrefix(old.ID, a) }),
		}
	}
	return out
}

// updaterOptions builds the updater: the agent's image, the agent's Docker socket and state
// volume, no network, no capability, started again until its work is over.
func updaterOptions(old container.InspectResponse, socket, stateDir, opID string) (client.ContainerCreateOptions, error) {
	var mounts []mount.Mount
	for _, m := range old.Mounts {
		switch m.Destination {
		case socket:
			mounts = append(mounts, mount.Mount{Type: mount.TypeBind, Source: m.Source, Target: m.Destination})
		case stateDir:
			src := m.Source
			if m.Type == mount.TypeVolume {
				src = m.Name
			}
			mounts = append(mounts, mount.Mount{Type: m.Type, Source: src, Target: m.Destination})
		}
	}
	if len(mounts) != 2 {
		return client.ContainerCreateOptions{}, errNotCopyable
	}
	short := opID
	if len(short) > 8 {
		short = short[:8]
	}
	opts, err := svc.ContainerConfig(svc.Spec{Name: "ferryway-svc-update-" + short, Image: old.Image,
		Cmd: []string{agentBinary, HelperCommand}})
	if err != nil {
		return opts, err
	}
	opts.Config.Env = []string{config.EnvStateDir + "=" + stateDir}
	opts.Config.Labels[LabelUpdate] = opID
	opts.Config.AttachStdin, opts.Config.AttachStdout, opts.Config.OpenStdin, opts.Config.StdinOnce = false, false, false, false
	for _, o := range old.HostConfig.SecurityOpt {
		if strings.HasPrefix(o, "label") { // SELinux: the socket is reached as the agent does
			opts.HostConfig.SecurityOpt = append(opts.HostConfig.SecurityOpt, o)
		}
	}
	opts.HostConfig.UsernsMode = old.HostConfig.UsernsMode
	opts.HostConfig.Mounts = mounts
	opts.HostConfig.Tmpfs = map[string]string{"/tmp": "rw,nosuid,nodev,noexec,size=16m"}
	opts.HostConfig.LogConfig = container.LogConfig{} // the Engine's default: its lines explain a failure
	opts.HostConfig.RestartPolicy = container.RestartPolicy{Name: container.RestartPolicyUnlessStopped}
	return opts, nil
}
