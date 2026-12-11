// Package definition reads the definition of a stack: the normalised Docker
// description of its containers, volumes and networks, and, for a Compose project,
// the Compose files, .env and env files read by a helper in a service container,
// plus the drift between those files and what the containers run (config hash).
package definition

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"path/filepath"
	"slices"
	"strings"
	"time"

	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/svc"
)

// Warning codes of a definition read (short, never secrets).
const (
	WarnHelperUnavailable = "helper_unavailable"
	WarnHelperFailed      = "helper_failed"
	WarnConfigFilesComma  = "config_files_comma"
	WarnAnonymousVolume   = "anonymous_volume"
	WarnEnvFileOutside    = "env_file_outside_working_dir"
	WarnBuiltLocally      = "built_locally"
	WarnInspectFailed     = "inspect_failed"
	WarnLabelsIncomplete  = "compose_labels_incomplete"
	WarnSystemPath        = "compose_path_is_system_path"
	// WarnServiceNotDeployed names a service of the Compose files without a container.
	WarnServiceNotDeployed = "service_not_deployed"
)

// ErrUnknownStack is returned when a stack key is not in the live inventory.
var ErrUnknownStack = errors.New("stack not in the inventory")

// TooLargeError fails a read whose file or description exceeds a size limit.
type TooLargeError struct{ What string } // a path, or "docker_description"

func (e *TooLargeError) Error() string { return "definition_too_large: " + e.What }

// Runner runs a service container (svc.Runner).
type Runner interface {
	Run(ctx context.Context, s svc.Spec) ([]byte, error)
}

// Reader reads definitions.
type Reader struct {
	Scanner *inventory.Scanner
	Runner  Runner // nil: the helper is unavailable (drift UNKNOWN)
	// NamePrefix of service containers; "ferryway-svc-" by default.
	NamePrefix    string
	HelperTimeout time.Duration // 60 s
}

func (r *Reader) api() inventory.API { return r.Scanner.API }

// Resolve finds a stack of the live inventory by key; ErrUnknownStack when absent.
func (r *Reader) Resolve(ctx context.Context, key string) (*inventory.Scan, *inventory.Stack, error) {
	scan, err := r.Scanner.Scan(ctx)
	if err != nil {
		return nil, nil, err
	}
	st := scan.Stack(key)
	if st == nil {
		return nil, nil, ErrUnknownStack
	}
	return scan, st, nil
}

// Read builds the DefinitionResult of a resolved stack.
func (r *Reader) Read(ctx context.Context, operationID string, scan *inventory.Scan, st *inventory.Stack, readFiles bool) (*agentv1.DefinitionResult, error) {
	res := &agentv1.DefinitionResult{StackKey: st.Key}
	desc, err := r.describe(ctx, scan, st, res)
	if err != nil {
		return nil, err
	}
	res.DockerDescription = desc

	if st.Kind != agentv1.StackKind_STACK_KIND_COMPOSE_PROJECT {
		res.Drift = agentv1.DefinitionDrift_DEFINITION_DRIFT_NOT_APPLICABLE
		return res, nil
	}
	labels := latestLabels(st)
	res.WorkingDir = labels.GetWorkingDir()
	res.ConfigFiles = labels.GetConfigFiles()
	res.EnvironmentFile = labels.GetEnvironmentFile()
	res.EnvironmentFiles = labels.GetEnvironmentFiles()
	res.WorkingDirMixed = workingDirMixed(st)
	res.ServiceHashes = serviceHashes(st)

	in := DriftInput{Services: res.ServiceHashes}
	switch {
	case !readFiles:
		in.NotApplicable = true
	case inventory.ConfigFilesSplitBroken(labels):
		res.Warnings = append(res.Warnings, WarnConfigFilesComma)
		in.HelperFailed = true
	case len(labels.GetConfigFiles()) == 0 || !filepath.IsAbs(labels.GetWorkingDir()):
		res.Warnings = append(res.Warnings, WarnLabelsIncomplete)
		in.HelperFailed = true
	case r.Runner == nil || scan.Own == nil:
		res.Warnings = append(res.Warnings, WarnHelperUnavailable)
		in.HelperFailed = true
	default:
		if err := r.readFiles(ctx, operationID, scan, labels, res, &in); err != nil {
			return nil, err
		}
	}
	drift, warns := Drift(in)
	res.Drift = drift
	res.Warnings = append(res.Warnings, warns...)
	return res, nil
}

// describe builds the normalised Docker description of the stack.
func (r *Reader) describe(ctx context.Context, scan *inventory.Scan, st *inventory.Stack, res *agentv1.DefinitionResult) ([]byte, error) {
	d := &Description{}
	volumes, networks := map[string]bool{}, map[string]bool{}
	for _, c := range describedContainers(st) {
		obj, err := DescribeContainer(c.Raw, scan.IDNames)
		if err != nil {
			return nil, err
		}
		d.Containers = append(d.Containers, obj)
		for _, m := range c.Inspect.Mounts {
			if m.Type == mount.TypeVolume && m.Name != "" {
				volumes[m.Name] = true
			}
		}
		if c.Inspect.NetworkSettings != nil {
			for n := range c.Inspect.NetworkSettings.Networks {
				networks[n] = true
			}
		}
	}
	for _, name := range sortedKeys(volumes) {
		v, err := r.api().VolumeInspect(ctx, name, client.VolumeInspectOptions{})
		if err != nil {
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			res.Warnings = append(res.Warnings, WarnInspectFailed+":volume:"+name)
			continue
		}
		obj, err := DescribeVolume(v.Raw)
		if err != nil {
			return nil, err
		}
		d.Volumes = append(d.Volumes, obj)
		if inventory.ConvertVolume(v.Volume).Anonymous {
			res.Warnings = append(res.Warnings, WarnAnonymousVolume+":"+name)
		}
	}
	for _, name := range sortedKeys(networks) {
		n, err := r.api().NetworkInspect(ctx, name, client.NetworkInspectOptions{})
		if err != nil {
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			res.Warnings = append(res.Warnings, WarnInspectFailed+":network:"+name)
			continue
		}
		obj, err := DescribeNetwork(n.Raw)
		if err != nil {
			return nil, err
		}
		d.Networks = append(d.Networks, obj)
	}
	b, err := d.Marshal()
	if err != nil {
		return nil, fmt.Errorf("encode docker description: %w", err)
	}
	if len(b) > MaxDescriptionBytes {
		return nil, &TooLargeError{What: "docker_description"}
	}
	return b, nil
}

// readFiles runs the helper and fills files, missing files, hashes and warnings.
func (r *Reader) readFiles(ctx context.Context, operationID string, scan *inventory.Scan, labels *agentv1.ComposeLabels,
	res *agentv1.DefinitionResult, in *DriftInput) error {
	req := &HelperRequest{
		Project:    labels.GetProject(),
		WorkingDir: filepath.Clean(labels.GetWorkingDir()),
	}
	for _, f := range labels.GetConfigFiles() {
		req.ConfigFiles = append(req.ConfigFiles, filepath.Clean(f))
	}
	for _, f := range labels.GetEnvironmentFiles() {
		req.EnvironmentFiles = append(req.EnvironmentFiles, filepath.Clean(f)) // absolute: checked by ConfigFilesSplitBroken
	}
	info, err := r.api().Info(ctx, client.InfoOptions{})
	if err != nil {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		res.Warnings = append(res.Warnings, WarnInspectFailed+":info")
		in.HelperFailed = true
		return nil
	}
	mounts := HelperMounts(req)
	for _, m := range mounts {
		// Never hand a system directory (/, /etc files, /proc, the node's Docker
		// data dir, containerd's) to a container that can read any file in it.
		if inventory.HelperRefused(m, info.Info.DockerRootDir) {
			res.Warnings = append(res.Warnings, WarnSystemPath)
			in.HelperFailed = true
			return nil
		}
	}
	var out []byte
	for {
		req.Mounted = mounts
		if len(mounts) == 0 {
			break // nothing exists: every file is missing
		}
		stdin, err := json.Marshal(req)
		if err != nil {
			return err
		}
		stdin = append(stdin, '\n')
		binds := make([]svc.Bind, 0, len(mounts))
		for _, m := range mounts {
			binds = append(binds, svc.Bind{Path: m, ReadOnly: true})
		}
		out, err = r.Runner.Run(ctx, svc.Spec{
			Name:      r.containerName(operationID),
			Image:     scan.Own.Inspect.Image,
			Cmd:       []string{"/usr/local/bin/ferryway-agent", HelperCommand},
			Binds:     binds,
			CapAdd:    []string{"DAC_READ_SEARCH"}, // K12: reads files of any owner, cannot write
			Stdin:     stdin,
			MaxStdout: 4 << 20,
			Timeout:   r.helperTimeout(),
		})
		var mb *svc.MissingBindError
		if errors.As(err, &mb) {
			n := len(mounts)
			mounts = slices.DeleteFunc(mounts, func(m string) bool { return m == mb.Path })
			if len(mounts) < n {
				continue
			}
		}
		if err != nil {
			if ctx.Err() != nil {
				return ctx.Err()
			}
			res.Warnings = append(res.Warnings, WarnHelperFailed)
			in.HelperFailed = true
			return nil
		}
		break
	}

	var hr HelperResponse
	if len(mounts) == 0 {
		hr.Missing = append(slices.Clone(req.ConfigFiles), req.EnvironmentFiles...)
	} else if err := json.Unmarshal(out, &hr); err != nil {
		res.Warnings = append(res.Warnings, WarnHelperFailed)
		in.HelperFailed = true
		return nil
	}
	if hr.TooLarge != "" {
		return &TooLargeError{What: hr.TooLarge}
	}
	total := 0
	for _, f := range hr.Files {
		total += len(f.Content)
		if len(f.Content) > MaxFileBytes || total > MaxFilesBytes {
			return &TooLargeError{What: f.Path}
		}
		sum := sha256.Sum256(f.Content)
		res.Files = append(res.Files, &agentv1.DefinitionFile{
			Path: f.Path, Role: f.Role, Content: f.Content, Sha256: hex.EncodeToString(sum[:]), MtimeUnixMs: f.MtimeUnixMs,
		})
	}
	res.MissingFiles = hr.Missing
	res.ComposeVersion = hr.ComposeVersion
	for _, f := range req.ConfigFiles {
		if slices.Contains(hr.Missing, f) {
			in.ConfigMissing = true
		}
	}
	if hr.Error != "" {
		res.Warnings = append(res.Warnings, hr.Error)
		in.HelperFailed = true
	}
	deployed := map[string]bool{}
	for _, s := range res.ServiceHashes {
		s.CurrentHash = hr.Hashes[s.Service]
		deployed[s.Service] = true
	}
	// A service in the files with no container (added and not started yet) means
	// the files differ from what runs. Services that may legitimately run no
	// container (scale 0) are left out; so are profile-gated ones, which
	// config --hash does not list (Compose 5.8.0).
	if hr.Error == "" {
		for _, name := range sortedKeys(hr.Hashes) {
			if !deployed[name] && !slices.Contains(hr.MayNotRun, name) {
				res.ServiceHashes = append(res.ServiceHashes, &agentv1.ServiceHash{
					Service: name, CurrentHash: hr.Hashes[name], NotDeployed: true,
				})
				res.Warnings = append(res.Warnings, WarnServiceNotDeployed+":"+name)
			}
		}
	}
	in.Services = res.ServiceHashes
	in.ComposeVersion = hr.ComposeVersion
	for _, p := range hr.EnvFilesOutside {
		res.Warnings = append(res.Warnings, WarnEnvFileOutside+":"+p)
	}
	for _, s := range hr.BuildOnly {
		res.Warnings = append(res.Warnings, WarnBuiltLocally+":"+s)
	}
	return nil
}

// HelperMounts returns the directories to mount: working_dir, plus the directory
// of every config file and of the environment_file label outside it; nested
// directories are covered by their parent.
func HelperMounts(req *HelperRequest) []string {
	dirs := []string{req.WorkingDir}
	for _, f := range append(slices.Clone(req.ConfigFiles), req.EnvironmentFiles...) {
		dirs = append(dirs, filepath.Dir(f))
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

func (r *Reader) containerName(operationID string) string {
	prefix := r.NamePrefix
	if prefix == "" {
		prefix = "ferryway-svc-"
	}
	id := strings.ReplaceAll(operationID, "-", "")
	if len(id) > 8 {
		id = id[:8]
	}
	var b [3]byte
	_, _ = rand.Read(b[:])
	// uuid7 ids share their first 8 hex digits for about 65 s: a random suffix
	// keeps two reads (and a leftover from a crash) from colliding.
	return prefix + sanitizeName(id) + "-" + hex.EncodeToString(b[:])
}

func (r *Reader) helperTimeout() time.Duration {
	if r.HelperTimeout > 0 {
		return r.HelperTimeout
	}
	return 60 * time.Second
}

func sanitizeName(s string) string {
	return strings.Map(func(c rune) rune {
		if (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') {
			return c
		}
		return 'x'
	}, s)
}

// describedContainers returns the containers that go into the Docker
// description: one-off containers (compose run) are short-lived and left out,
// like in the central's read signature, unless the stack has nothing else.
func describedContainers(st *inventory.Stack) []*inventory.Container {
	out := make([]*inventory.Container, 0, len(st.Containers))
	for _, c := range st.Containers {
		if c.Compose == nil || !c.Compose.Oneoff {
			out = append(out, c)
		}
	}
	if len(out) == 0 {
		return st.Containers
	}
	return out
}

// latestLabels returns the Compose labels of the most recently created
// non-one-off container (K2: after a move only recreated containers carry the
// new labels), or of the most recent container when all are one-off.
func latestLabels(st *inventory.Stack) *agentv1.ComposeLabels {
	var best, bestAny *inventory.Container
	for _, c := range st.Containers {
		if c.Compose == nil {
			continue
		}
		if bestAny == nil || c.Created.After(bestAny.Created) {
			bestAny = c
		}
		if !c.Compose.Oneoff && (best == nil || c.Created.After(best.Created)) {
			best = c
		}
	}
	if best == nil {
		best = bestAny
	}
	if best == nil {
		return nil
	}
	return best.Compose
}

func workingDirMixed(st *inventory.Stack) bool {
	wd := ""
	for _, c := range st.Containers {
		if c.Compose == nil || c.Compose.Oneoff {
			continue
		}
		if wd == "" {
			wd = c.Compose.WorkingDir
		} else if c.Compose.WorkingDir != wd {
			return true
		}
	}
	return false
}

// serviceHashes lists one entry per service, from its most recently created
// non-one-off container, sorted by service.
func serviceHashes(st *inventory.Stack) []*agentv1.ServiceHash {
	latest := map[string]*inventory.Container{}
	for _, c := range st.Containers {
		if c.Compose == nil || c.Compose.Oneoff || c.Compose.Service == "" {
			continue
		}
		if p := latest[c.Compose.Service]; p == nil || c.Created.After(p.Created) {
			latest[c.Compose.Service] = c
		}
	}
	var out []*agentv1.ServiceHash
	for _, svcName := range sortedKeys(latest) {
		c := latest[svcName]
		out = append(out, &agentv1.ServiceHash{
			Service: svcName, LabelHash: c.Compose.ConfigHash, DeployedComposeVersion: c.Compose.ComposeVersion,
		})
	}
	return out
}

func sortedKeys[V any](m map[string]V) []string {
	out := make([]string, 0, len(m))
	for k := range m {
		out = append(out, k)
	}
	slices.Sort(out)
	return out
}
