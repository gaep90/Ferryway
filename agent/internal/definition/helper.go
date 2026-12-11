package definition

import (
	"bufio"
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"time"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// HelperCommand is the agent subcommand run inside the service container.
const HelperCommand = "definition-helper"

// ComposeBinary is the standalone Compose binary in the agent image (pinned
// 5.8.0, K13). It is called directly; no Docker CLI is shipped.
const ComposeBinary = "/usr/local/bin/docker-compose"

// Size limits of a definition read (stage 4 design).
const (
	MaxFileBytes        = 1 << 20
	MaxFilesBytes       = 2 << 20
	MaxDescriptionBytes = 1 << 20
)

const (
	maxRequestBytes  = 1 << 20
	maxComposeOutput = 4 << 20
	composeTimeout   = 40 * time.Second
)

// Helper failure codes (never Compose's own output: it can quote file content).
const (
	HelperErrComposeVersion = "compose_version_failed"
	HelperErrComposeHash    = "compose_config_hash_failed"
	HelperErrComposeJSON    = "compose_config_json_failed"
)

// HelperRequest is the one JSON line the agent writes on the helper's stdin.
// Every path comes from the labels the agent read; none from the central.
type HelperRequest struct {
	Project     string   `json:"project"`
	WorkingDir  string   `json:"working_dir"`
	ConfigFiles []string `json:"config_files"`
	// EnvironmentFiles is the environment_file label split on ",", in label
	// order: one --env-file each (later files override earlier ones).
	EnvironmentFiles []string `json:"environment_files,omitempty"`
	// Mounted lists the directories mounted read-only at their host path; a file
	// outside them is missing (the container's own files are never read).
	Mounted []string `json:"mounted"`
}

// HelperFile is one file read by the helper.
type HelperFile struct {
	Path        string           `json:"path"`
	Role        agentv1.FileRole `json:"role"`
	Content     []byte           `json:"content"`
	SHA256      string           `json:"sha256"`
	MtimeUnixMs int64            `json:"mtime_unix_ms"`
}

// HelperResponse is the one JSON document the helper writes on stdout.
type HelperResponse struct {
	Files          []HelperFile      `json:"files"`
	Missing        []string          `json:"missing"`
	TooLarge       string            `json:"too_large,omitempty"` // path of the file over a limit
	ComposeVersion string            `json:"compose_version,omitempty"`
	Hashes         map[string]string `json:"hashes,omitempty"`
	Error          string            `json:"error,omitempty"` // one of the HelperErr codes
	// EnvFilesOutside lists service env_file paths outside working_dir (not saved).
	EnvFilesOutside []string `json:"env_files_outside,omitempty"`
	// BuildOnly lists services with build: and no image: (built locally).
	BuildOnly []string `json:"build_only,omitempty"`
	// MayNotRun lists services that may legitimately have no container: scale or
	// deploy.replicas is 0, or not a literal number (interpolated). config --hash
	// lists them (checked with Compose 5.8.0) but `up` starts none.
	MayNotRun []string `json:"may_not_run,omitempty"`
}

// HelperMain runs the helper: one request on stdin, one response on stdout.
// It never writes file content or Compose output anywhere else.
func HelperMain(stdin io.Reader, stdout io.Writer, composeBin string) int {
	var req HelperRequest
	if err := json.NewDecoder(io.LimitReader(stdin, maxRequestBytes)).Decode(&req); err != nil {
		return 2
	}
	if !req.valid() {
		return 2
	}
	resp := runHelper(context.Background(), &req, composeBin)
	enc := json.NewEncoder(stdout)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(resp); err != nil {
		return 1
	}
	return 0
}

func (r *HelperRequest) valid() bool {
	paths := append(append(append([]string{r.WorkingDir}, r.ConfigFiles...), r.Mounted...), r.EnvironmentFiles...)
	for _, p := range paths {
		if !filepath.IsAbs(p) || filepath.Clean(p) != p {
			return false
		}
	}
	return r.Project != "" && len(r.ConfigFiles) > 0
}

func (r *HelperRequest) mounted(p string) bool {
	return slices.ContainsFunc(r.Mounted, func(d string) bool { return within(p, d) })
}

type helper struct {
	req     *HelperRequest
	resp    *HelperResponse
	seen    map[string]bool
	total   int
	compose string
}

func runHelper(ctx context.Context, req *HelperRequest, composeBin string) *HelperResponse {
	h := &helper{req: req, resp: &HelperResponse{Missing: []string{}, Files: []HelperFile{}}, seen: map[string]bool{}, compose: composeBin}
	for _, f := range req.ConfigFiles {
		if !h.read(f, agentv1.FileRole_FILE_ROLE_COMPOSE, true) {
			return h.resp
		}
	}
	for _, f := range req.EnvironmentFiles {
		if !h.read(f, agentv1.FileRole_FILE_ROLE_ENV_FILE_LABEL, true) {
			return h.resp
		}
	}
	if !h.read(filepath.Join(req.WorkingDir, ".env"), agentv1.FileRole_FILE_ROLE_DOTENV, false) {
		return h.resp
	}
	for _, f := range req.ConfigFiles {
		if slices.Contains(h.resp.Missing, f) {
			return h.resp // moved: Compose cannot load the project
		}
	}
	if !req.mounted(req.WorkingDir) {
		return h.resp
	}

	out, err := h.run(ctx, "version", "--short")
	if err != nil {
		h.resp.Error = HelperErrComposeVersion
		return h.resp
	}
	h.resp.ComposeVersion = strings.TrimSpace(string(out))

	if out, err = h.run(ctx, h.projectArgs("config", "--hash", "*")...); err != nil {
		h.resp.Error = HelperErrComposeHash
	} else {
		h.resp.Hashes = parseHashes(out)
	}

	out, err = h.run(ctx, h.projectArgs("config", "--format", "json", "--no-interpolate")...)
	if err != nil {
		if h.resp.Error == "" {
			h.resp.Error = HelperErrComposeJSON
		}
		return h.resp
	}
	var cfg struct {
		Services map[string]struct {
			EnvFile []struct {
				Path     string `json:"path"`
				Required *bool  `json:"required"`
			} `json:"env_file"`
			Build  json.RawMessage `json:"build"`
			Image  string          `json:"image"`
			Scale  json.RawMessage `json:"scale"`
			Deploy struct {
				Replicas json.RawMessage `json:"replicas"`
			} `json:"deploy"`
		} `json:"services"`
	}
	if err := json.Unmarshal(out, &cfg); err != nil {
		if h.resp.Error == "" {
			h.resp.Error = HelperErrComposeJSON
		}
		return h.resp
	}
	names := make([]string, 0, len(cfg.Services))
	for n := range cfg.Services {
		names = append(names, n)
	}
	slices.Sort(names)
	for _, n := range names {
		svc := cfg.Services[n]
		if len(svc.Build) > 0 && string(svc.Build) != "null" && svc.Image == "" {
			h.resp.BuildOnly = append(h.resp.BuildOnly, n)
		}
		if mayBeZero(svc.Scale) || mayBeZero(svc.Deploy.Replicas) {
			h.resp.MayNotRun = append(h.resp.MayNotRun, n)
		}
		for _, ef := range svc.EnvFile {
			p := ef.Path
			if !filepath.IsAbs(p) {
				p = filepath.Join(req.WorkingDir, p)
			}
			p = filepath.Clean(p)
			if !within(p, req.WorkingDir) {
				if !slices.Contains(h.resp.EnvFilesOutside, p) {
					h.resp.EnvFilesOutside = append(h.resp.EnvFilesOutside, p)
				}
				continue
			}
			required := ef.Required == nil || *ef.Required
			if !h.read(p, agentv1.FileRole_FILE_ROLE_SERVICE_ENV_FILE, required) {
				return h.resp
			}
		}
	}
	return h.resp
}

// read adds one file. It returns false when a size limit was hit (the response
// then names the file and the helper stops).
func (h *helper) read(p string, role agentv1.FileRole, required bool) bool {
	if h.seen[p] {
		return true
	}
	h.seen[p] = true
	missing := func() bool {
		if required {
			h.resp.Missing = append(h.resp.Missing, p)
		}
		return true
	}
	if !h.req.mounted(p) {
		return missing()
	}
	st, err := os.Stat(p)
	if err != nil || !st.Mode().IsRegular() {
		return missing()
	}
	if st.Size() > MaxFileBytes {
		h.resp.TooLarge = p
		return false
	}
	f, err := os.Open(p)
	if err != nil {
		return missing()
	}
	defer f.Close()
	b, err := io.ReadAll(io.LimitReader(f, MaxFileBytes+1))
	if err != nil {
		return missing()
	}
	if len(b) > MaxFileBytes || h.total+len(b) > MaxFilesBytes {
		h.resp.TooLarge = p
		return false
	}
	h.total += len(b)
	sum := sha256.Sum256(b)
	h.resp.Files = append(h.resp.Files, HelperFile{
		Path: p, Role: role, Content: b, SHA256: hex.EncodeToString(sum[:]), MtimeUnixMs: st.ModTime().UnixMilli(),
	})
	return true
}

// projectArgs builds the Compose arguments that reproduce the deployment's
// project (K2 recipe, D1, K13): -p, --project-directory, one -f per config file
// and --env-file only when the label exists; run from "/".
func (h *helper) projectArgs(cmd ...string) []string {
	args := []string{"-p", h.req.Project, "--project-directory", h.req.WorkingDir}
	for _, f := range h.req.ConfigFiles {
		args = append(args, "-f", f)
	}
	for _, f := range h.req.EnvironmentFiles {
		args = append(args, "--env-file", f)
	}
	return append(args, cmd...)
}

var errComposeOutput = errors.New("compose output too large")

// run executes Compose with a minimal environment. stderr is discarded: Compose
// errors can quote file lines and values.
func (h *helper) run(ctx context.Context, args ...string) ([]byte, error) {
	ctx, cancel := context.WithTimeout(ctx, composeTimeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, h.compose, args...)
	cmd.Dir = "/"
	cmd.Env = []string{"PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/tmp"}
	var out bytes.Buffer
	cmd.Stdout = &capWriter{buf: &out, max: maxComposeOutput}
	cmd.Stderr = io.Discard
	if err := cmd.Run(); err != nil {
		return nil, err
	}
	return out.Bytes(), nil
}

type capWriter struct {
	buf *bytes.Buffer
	max int
}

func (c *capWriter) Write(p []byte) (int, error) {
	if c.buf.Len()+len(p) > c.max {
		return 0, errComposeOutput
	}
	return c.buf.Write(p)
}

// mayBeZero reports whether a scale or replicas value (config --no-interpolate
// output: a number, or a string when it holds a variable) is 0 or not a literal
// number.
func mayBeZero(v json.RawMessage) bool {
	s := strings.TrimSpace(string(v))
	if s == "" || s == "null" {
		return false
	}
	var n json.Number
	if err := json.Unmarshal(v, &n); err != nil {
		return true // a string such as "${N:-0}"
	}
	f, err := n.Float64()
	return err != nil || f == 0
}

// parseHashes reads "<service> <hash>" lines of `config --hash`.
func parseHashes(out []byte) map[string]string {
	m := map[string]string{}
	sc := bufio.NewScanner(bytes.NewReader(out))
	for sc.Scan() {
		f := strings.Fields(sc.Text())
		if len(f) == 2 {
			m[f[0]] = f[1]
		}
	}
	return m
}

// within reports whether p is dir or below it.
func within(p, dir string) bool {
	return p == dir || dir == "/" || strings.HasPrefix(p, dir+"/")
}
