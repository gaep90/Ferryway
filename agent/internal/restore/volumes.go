package restore

import (
	"context"
	"maps"
	"slices"
	"strings"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// Local volume types accepted for creation: bind-backed ("none" with o=bind), network
// volumes (recreated only, never written by a restore) and tmpfs. Any other type would
// mount a host device chosen by the central.
var localVolumeTypes = map[string]bool{"": true, "none": true, "nfs": true, "nfs4": true, "cifs": true, "tmpfs": true}

func validateVolumeCreate(op *agentv1.Operation) error {
	p := op.GetRestoreVolumeCreate()
	if p == nil {
		return invalid("restore.volume.create parameters missing")
	}
	if !objectNamePattern.MatchString(p.GetName()) || len(p.GetName()) == 64 && isHex(p.GetName()) {
		return invalid("invalid volume name") // anonymous (64-hex) names are never recreated
	}
	if d := p.GetDriver(); d != "" && !driverPattern.MatchString(d) {
		return invalid("invalid volume driver")
	}
	if err := validMap("driver options", p.GetDriverOpts(), optionKeyPattern); err != nil {
		return err
	}
	if err := validMap("labels", p.GetLabels(), labelKeyPattern); err != nil {
		return err
	}
	if driverName(p.GetDriver()) == "local" {
		return validLocalOpts(p.GetDriverOpts())
	}
	return nil
}

// validLocalOpts checks the options of a local volume (type, o, device; spikes/stage4 K4).
func validLocalOpts(opts map[string]string) error {
	for k := range opts {
		if k != "type" && k != "o" && k != "device" {
			return invalid("unsupported local volume option")
		}
	}
	t := opts["type"]
	if !localVolumeTypes[t] {
		return invalid("unsupported local volume type")
	}
	if t == "none" || t == "" && opts["device"] != "" {
		dev := opts["device"]
		if !isAbsClean(dev) || !hasBindOption(opts["o"]) {
			return invalid("bind-backed volume needs an absolute device and o=bind")
		}
		if protectedPath(dev, "") {
			return invalid("bind-backed volume on a system path")
		}
	}
	return nil
}

func hasBindOption(o string) bool {
	for _, f := range strings.Split(o, ",") {
		if f == "bind" || f == "rbind" {
			return true
		}
	}
	return false
}

func driverName(d string) string {
	if d == "" {
		return "local"
	}
	return d
}

func runVolumeCreate(ctx context.Context, e *Executor, r *run, op *agentv1.Operation) (*agentv1.OperationResult, error) {
	p := op.GetRestoreVolumeCreate()
	res := &agentv1.RestoreVolumeCreateResult{}
	out := &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_RestoreVolumeCreate{RestoreVolumeCreate: res}}
	r.progress("volume.create", -1)
	if dev := p.GetDriverOpts()["device"]; driverName(p.GetDriver()) == "local" && dev != "" && hasBindOption(p.GetDriverOpts()["o"]) {
		if err := hostPathOK(dev, e.dockerRoot(ctx)); err != nil {
			return out, err
		}
	}
	cur, err := e.API.VolumeInspect(ctx, p.GetName(), client.VolumeInspectOptions{})
	switch {
	case cerrdefs.IsNotFound(err):
		created, err := e.API.VolumeCreate(ctx, client.VolumeCreateOptions{
			Name: p.GetName(), Driver: p.GetDriver(), DriverOpts: p.GetDriverOpts(), Labels: p.GetLabels(),
		})
		if err != nil {
			return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_DOCKER, "volume_create: "+p.GetName())
		}
		// Creating an existing name returns that volume: compare again (race with another creator).
		if !sameVolume(created.Volume.Driver, created.Volume.Options, p) {
			return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_CONFLICT, "volume: "+p.GetName())
		}
		res.Created = true
		return out, nil
	case err != nil:
		return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_DOCKER, "volume_inspect: "+p.GetName())
	}
	if !sameVolume(cur.Volume.Driver, cur.Volume.Options, p) {
		return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_CONFLICT, "volume: "+p.GetName())
	}
	res.Existed = true
	res.LabelsDiffer = !maps.Equal(nonNilMap(cur.Volume.Labels), nonNilMap(p.GetLabels()))
	return out, nil
}

func sameVolume(driver string, opts map[string]string, p *agentv1.RestoreVolumeCreateParams) bool {
	return driverName(driver) == driverName(p.GetDriver()) && maps.Equal(nonNilMap(opts), nonNilMap(p.GetDriverOpts()))
}

func nonNilMap(m map[string]string) map[string]string {
	if m == nil {
		return map[string]string{}
	}
	return m
}

func isHex(s string) bool {
	for _, c := range s {
		if (c < '0' || c > '9') && (c < 'a' || c > 'f') {
			return false
		}
	}
	return true
}

// hostPathOK checks a host path from the copy before anything is written there:
// absolute, clean, no ':' or ',' (legacy bind syntax), not on the system list.
func hostPathOK(p, dockerRoot string) error {
	if !isAbsClean(p) || p == "/" || strings.ContainsAny(p, ":,\x00") {
		return fail(agentv1.RestoreFailure_RESTORE_FAILURE_UNSUPPORTED_PATH, p)
	}
	if protectedPath(p, dockerRoot) {
		return fail(agentv1.RestoreFailure_RESTORE_FAILURE_SYSTEM_PATH, p)
	}
	return nil
}

// standardDirs are top-level directories of the host never written as a whole (a restore
// runs with --delete); their subdirectories are allowed (e.g. /etc/<app>, /srv/<app>).
var standardDirs = []string{"/bin", "/boot", "/etc", "/home", "/lib", "/lib32", "/lib64", "/libx32", "/media", "/mnt",
	"/opt", "/root", "/sbin", "/srv", "/tmp", "/usr", "/var"}

// protectedPath: the stage 4 system list (Docker and containerd data, /proc, /sys, /dev,
// /run, a few /etc files), a standard top-level directory itself, or any directory that
// contains the Docker or containerd data (e.g. /var/lib).
func protectedPath(p, dockerRoot string) bool {
	if sys, _ := inventory.SystemPath(p, dockerRoot); sys || slices.Contains(standardDirs, p) {
		return true
	}
	if dockerRoot == "" {
		dockerRoot = inventory.DefaultDockerRootDir
	}
	for _, d := range []string{dockerRoot, inventory.ContainerdRootDir} {
		if within(d, p) {
			return true
		}
	}
	return false
}

// dockerRoot returns DockerRootDir of docker info ("" when unknown: the default is used).
func (e *Executor) dockerRoot(ctx context.Context) string {
	info, err := e.API.Info(ctx, client.InfoOptions{})
	if err != nil {
		return ""
	}
	return info.Info.DockerRootDir
}
