package restore

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"slices"
	"time"

	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/api/types/network"

	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// BundlePath is where the central puts the definition in a copy's metadata snapshot
// (contract with the backup stage, docs/dev/stage10-design.md): the stage 4 definition
// bundle of the version linked to the copy, canonical JSON.
const BundlePath = "/ferryway/definition/bundle.json"

// Bundle is the stage 4 definition bundle (format 1).
type Bundle struct {
	Format    int             `json:"format"`
	Compose   *BundleCompose  `json:"compose"`
	Portainer json.RawMessage `json:"portainer"`
	Docker    *Description    `json:"docker"`
}

// BundleCompose is the Compose part: files read from the node with their roles.
type BundleCompose struct {
	WorkingDir      string       `json:"working_dir"`
	ConfigFiles     []string     `json:"config_files"`
	EnvironmentFile string       `json:"environment_file"`
	MissingFiles    []string     `json:"missing_files"`
	Files           []BundleFile `json:"files"`
}

// BundleFile is one file: role compose | dotenv | env_file_label | service_env_file.
type BundleFile struct {
	Path       string `json:"path"`
	Role       string `json:"role"`
	ContentB64 string `json:"content_b64"`
}

// Description is the stage 4 normalised Docker description.
type Description struct {
	Containers []DescContainer   `json:"containers"`
	Volumes    []json.RawMessage `json:"volumes"`
	Networks   []json.RawMessage `json:"networks"`
}

// DescContainer is one container of the description: inspect fields kept by stage 4.
type DescContainer struct {
	Name            string                `json:"Name"`
	Image           string                `json:"Image"` // image ID on the origin node
	Config          *container.Config     `json:"Config"`
	HostConfig      *container.HostConfig `json:"HostConfig"`
	NetworkSettings *struct {
		Networks map[string]*network.EndpointSettings `json:"Networks"`
	} `json:"NetworkSettings"`
}

// fetchBundle reads the definition from the copy's metadata snapshot in a service
// container (restic dump, read-only, spikes/stage10 R1) and checks its shape.
func (e *Executor) fetchBundle(ctx context.Context, r *run, own *inventory.Container,
	repo *agentv1.RestoreRepository, snapshot string) (*Bundle, error) {
	access, err := e.helperRepo(repo)
	if err != nil {
		return nil, err
	}
	hr, err := e.runHelper(ctx, own, &svcSpec{
		opID: r.id, network: true, timeout: 10 * time.Minute,
		req: &HelperRequest{Action: ActionDump, Repo: access, Snapshot: snapshot, DumpPath: BundlePath},
	})
	if err != nil {
		return nil, err
	}
	for _, m := range hr.ResticErrors {
		e.log().Warn("restic error", "operation_id", r.id, "message", bound(m))
	}
	if hr.Error == HErrSourceMissing {
		return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_DEFINITION_MISSING, BundlePath)
	}
	if hr.Error != "" {
		return nil, helperFailure(hr)
	}
	return ParseBundle(hr.Content)
}

// ParseBundle decodes and checks a bundle. Errors never quote its content.
func ParseBundle(b []byte) (*Bundle, error) {
	var bd Bundle
	dec := json.NewDecoder(bytes.NewReader(b))
	if err := dec.Decode(&bd); err != nil || bd.Format != 1 {
		return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_DEFINITION_INVALID, "bundle")
	}
	if d := bd.Docker; d != nil {
		seen := map[string]bool{}
		for _, c := range d.Containers {
			if !containerNamePattern.MatchString(c.Name) || seen[c.Name] || c.Config == nil || c.HostConfig == nil {
				return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_DEFINITION_INVALID, "docker description")
			}
			seen[c.Name] = true
		}
	}
	return &bd, nil
}

// images returns the image references of the description with their containers, sorted.
func (d *Description) images() ([]string, map[string][]string) {
	users := map[string][]string{}
	for _, c := range d.Containers {
		ref := c.Config.Image
		if ref == "" {
			ref = c.Image // image ID only
		}
		users[ref] = append(users[ref], c.Name)
	}
	refs := make([]string, 0, len(users))
	for k := range users {
		refs = append(refs, k)
	}
	slices.Sort(refs)
	return refs, users
}

// composeProject returns the Compose project of the description ("" for a single
// container); several projects make the description invalid.
func (d *Description) composeProject() (string, error) {
	project := ""
	for _, c := range d.Containers {
		p := c.Config.Labels[inventory.LabelProject]
		switch {
		case p == "":
			continue
		case project == "":
			project = p
		case p != project:
			return "", fail(agentv1.RestoreFailure_RESTORE_FAILURE_DEFINITION_INVALID, "several projects")
		}
	}
	return project, nil
}

// decodeFiles returns the files of the Compose part with their content.
func (c *BundleCompose) decodeFiles() ([]HelperFile, error) {
	var out []HelperFile
	for _, f := range c.Files {
		content, err := base64.StdEncoding.DecodeString(f.ContentB64)
		if err != nil || !isAbsClean(f.Path) {
			return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_DEFINITION_INVALID, "compose files")
		}
		mode := uint32(0o644)
		if f.Role != "compose" { // .env and env files carry values: owner only
			mode = 0o600
		}
		out = append(out, HelperFile{Path: f.Path, Content: content, Mode: mode})
	}
	return out, nil
}

func sortStrings(s []string) { slices.Sort(s) }
