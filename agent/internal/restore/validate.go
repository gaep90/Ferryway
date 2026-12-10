package restore

import (
	"net/url"
	"regexp"
	"strings"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/state"
)

var (
	// snapshotPattern: full restic snapshot ids only (never "latest" or a prefix).
	snapshotPattern = regexp.MustCompile(`^[0-9a-f]{64}$`)
	// Docker's rule for volume and network names ([a-zA-Z0-9][a-zA-Z0-9_.-]+).
	objectNamePattern = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,254}$`)
	// Compose project names (lower-case letters, digits, "-" and "_").
	composeProjectPattern = regexp.MustCompile(`^[a-z0-9][a-z0-9_-]{0,254}$`)
	stackKeyPattern       = regexp.MustCompile(`^(compose|container):[a-zA-Z0-9][a-zA-Z0-9_.-]{0,254}$`)
	containerNamePattern  = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,254}$`)
	driverPattern         = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9._/:-]{0,127}$`)
	optionKeyPattern      = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$`)
	labelKeyPattern       = regexp.MustCompile(`^[a-zA-Z0-9][a-zA-Z0-9._/-]{0,254}$`)
	uuidPattern           = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
	hostPattern           = regexp.MustCompile(`^[a-zA-Z0-9.:\[\]-]{1,253}$`)
)

const (
	maxMapEntries = 100
	maxValueLen   = 4096
	maxItems      = 200
)

// validRepository checks the repository access: rest:https://<host>[:port]/repo/<uuid>/<uuid>/,
// no user-info, query or fragment, and a password.
func validRepository(r *agentv1.RestoreRepository) error {
	if r == nil {
		return invalid("repository missing")
	}
	if r.GetPassword() == "" || len(r.GetPassword()) > maxValueLen {
		return invalid("repository password missing")
	}
	raw, ok := strings.CutPrefix(r.GetUrl(), "rest:")
	if !ok || len(raw) > 1024 {
		return invalid("repository url must start with rest:https://")
	}
	u, err := url.Parse(raw)
	if err != nil || u.Scheme != "https" || u.User != nil || u.RawQuery != "" || u.Fragment != "" || u.Opaque != "" ||
		!hostPattern.MatchString(u.Host) || u.RawPath != "" {
		return invalid("invalid repository url")
	}
	parts := strings.Split(strings.TrimSuffix(u.Path, "/"), "/")
	if len(parts) != 4 || parts[0] != "" || parts[1] != "repo" || !uuidPattern.MatchString(parts[2]) || !uuidPattern.MatchString(parts[3]) {
		return invalid("invalid repository path")
	}
	return nil
}

func validMap(what string, m map[string]string, key *regexp.Regexp) error {
	if len(m) > maxMapEntries {
		return invalid("too many %s", what)
	}
	for k, v := range m {
		if !key.MatchString(k) || len(v) > maxValueLen || strings.ContainsRune(v, 0) {
			return invalid("invalid %s", what) // never echo values: options can be secret (K4)
		}
	}
	return nil
}

// helperRepo builds the service container's repository access from the node identity.
func (e *Executor) helperRepo(r *agentv1.RestoreRepository) (*HelperRepo, error) {
	if e.Identity == nil {
		return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_REPOSITORY, "no_identity")
	}
	id, err := e.Identity()
	if err != nil {
		return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_REPOSITORY, "no_identity")
	}
	key, err := state.EncodeKey(id.Key)
	if err != nil {
		return nil, fail(agentv1.RestoreFailure_RESTORE_FAILURE_REPOSITORY, "no_identity")
	}
	return &HelperRepo{
		URL:       r.GetUrl(),
		Password:  r.GetPassword(),
		ClientPEM: string(id.CertPEM) + string(key),
		CAPEM:     string(state.EncodeCertPEM(id.CA)),
	}, nil
}
