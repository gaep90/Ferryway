package definition

import (
	"strings"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// WarnComposeVersionDiffers is added when a hash mismatch involves a deployment
// made by another Compose version than the helper's.
const WarnComposeVersionDiffers = "compose_version_differs"

// DriftInput is what the drift decision needs.
type DriftInput struct {
	NotApplicable  bool // single container, or read_compose_files = false
	ConfigMissing  bool // a config_files entry is missing
	HelperFailed   bool
	Services       []*agentv1.ServiceHash
	ComposeVersion string // Compose used by the helper
}

// Drift applies the stage 4 decision table (K2, K8); the first matching row wins.
// A service marked NotDeployed (in the files, no container) differs by definition
// and never counts for the Compose version rows.
// It returns the drift and the warnings to add.
func Drift(in DriftInput) (agentv1.DefinitionDrift, []string) {
	switch {
	case in.NotApplicable:
		return agentv1.DefinitionDrift_DEFINITION_DRIFT_NOT_APPLICABLE, nil
	case in.ConfigMissing:
		return agentv1.DefinitionDrift_DEFINITION_DRIFT_MOVED, nil
	case in.HelperFailed || len(in.Services) == 0:
		return agentv1.DefinitionDrift_DEFINITION_DRIFT_UNKNOWN, nil
	}
	for _, s := range in.Services {
		if s.CurrentHash == "" || (s.DeployedComposeVersion == "" && !s.NotDeployed) {
			return agentv1.DefinitionDrift_DEFINITION_DRIFT_UNKNOWN, nil
		}
	}
	helperMajor := major(in.ComposeVersion)
	newer, otherVersion := false, false
	for _, s := range in.Services {
		if s.NotDeployed {
			newer = true // in the files, no container: nothing to compare versions with
			continue
		}
		if s.CurrentHash == s.LabelHash {
			continue
		}
		if major(s.DeployedComposeVersion) != helperMajor {
			return agentv1.DefinitionDrift_DEFINITION_DRIFT_UNKNOWN, []string{WarnComposeVersionDiffers}
		}
		newer = true
		if normVersion(s.DeployedComposeVersion) != normVersion(in.ComposeVersion) {
			otherVersion = true
		}
	}
	if newer {
		if otherVersion {
			return agentv1.DefinitionDrift_DEFINITION_DRIFT_NEWER, []string{WarnComposeVersionDiffers}
		}
		return agentv1.DefinitionDrift_DEFINITION_DRIFT_NEWER, nil
	}
	return agentv1.DefinitionDrift_DEFINITION_DRIFT_NONE, nil
}

func normVersion(v string) string { return strings.TrimPrefix(strings.TrimSpace(v), "v") }

// major returns the major version ("5" for "v5.8.0"); "" when empty.
func major(v string) string {
	v = normVersion(v)
	m, _, _ := strings.Cut(v, ".")
	return m
}
