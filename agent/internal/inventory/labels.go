package inventory

import (
	"slices"
	"strconv"
	"strings"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// Compose labels read by the agent (spikes/stage4 K1). Other labels are never
// sent in the inventory: they can hold credentials.
const (
	LabelProject         = "com.docker.compose.project"
	LabelService         = "com.docker.compose.service"
	LabelWorkingDir      = "com.docker.compose.project.working_dir"
	LabelConfigFiles     = "com.docker.compose.project.config_files"
	LabelEnvironmentFile = "com.docker.compose.project.environment_file"
	LabelContainerNumber = "com.docker.compose.container-number"
	LabelOneoff          = "com.docker.compose.oneoff"
	LabelDependsOn       = "com.docker.compose.depends_on"
	LabelConfigHash      = "com.docker.compose.config-hash"
	LabelVersion         = "com.docker.compose.version"
	LabelVolume          = "com.docker.compose.volume"
	LabelNetwork         = "com.docker.compose.network"
	// LabelReplace is written by Compose on a recreated container only (observed
	// with Compose 5.8.0 `up --force-recreate`, agent integration test): it
	// records the replacement, not the configuration.
	LabelReplace = "com.docker.compose.replace"
)

// LabelFerryway marks Ferryway's own containers (agent, central, caddy, service
// containers); every container carrying it is left out of the inventory.
const LabelFerryway = "io.ferryway.component"

// ParseCompose reads the Compose labels of a container. It returns nil when the
// container has no (or an empty) project label: a `docker run` container (K1).
func ParseCompose(labels map[string]string) *agentv1.ComposeLabels {
	project := labels[LabelProject]
	if project == "" {
		return nil
	}
	cl := &agentv1.ComposeLabels{
		Project:         project,
		Service:         labels[LabelService],
		WorkingDir:      labels[LabelWorkingDir],
		EnvironmentFile: labels[LabelEnvironmentFile],
		Oneoff:          strings.EqualFold(labels[LabelOneoff], "true"),
		DependsOn:       ParseDependsOn(labels[LabelDependsOn]),
		ConfigHash:      labels[LabelConfigHash],
		ComposeVersion:  labels[LabelVersion],
	}
	if v := labels[LabelConfigFiles]; v != "" {
		cl.ConfigFiles = strings.Split(v, ",")
	}
	// Several --env-file flags are joined with "," in label order (checked with
	// Compose 5.7.1 and 5.8.0); later files override earlier ones.
	if v := labels[LabelEnvironmentFile]; v != "" {
		cl.EnvironmentFiles = strings.Split(v, ",")
	}
	if n, err := strconv.ParseUint(labels[LabelContainerNumber], 10, 32); err == nil {
		cl.ContainerNumber = uint32(n)
	}
	return cl
}

// ConfigFilesSplitBroken reports whether splitting the config_files or the
// environment_file label on "," produced an entry that is not an absolute path.
// Compose writes absolute paths (K1), so such an entry means a path contained a
// comma and the list cannot be trusted: the definition read then falls back to
// the Docker description.
func ConfigFilesSplitBroken(cl *agentv1.ComposeLabels) bool {
	for _, f := range append(slices.Clone(cl.GetConfigFiles()), cl.GetEnvironmentFiles()...) {
		if !strings.HasPrefix(f, "/") {
			return true
		}
	}
	return false
}

// ParseDependsOn parses "service:condition:restart" entries joined by ",",
// sorted by service because Compose writes them in an unstable order (K1).
func ParseDependsOn(v string) []*agentv1.ComposeDependency {
	if v == "" {
		return nil
	}
	var out []*agentv1.ComposeDependency
	for _, e := range strings.Split(v, ",") {
		if e == "" {
			continue
		}
		parts := strings.SplitN(e, ":", 3)
		d := &agentv1.ComposeDependency{Service: parts[0]}
		if len(parts) > 1 {
			d.Condition = parts[1]
		}
		if len(parts) > 2 {
			d.Restart = strings.EqualFold(parts[2], "true")
		}
		out = append(out, d)
	}
	slices.SortStableFunc(out, func(a, b *agentv1.ComposeDependency) int {
		if c := strings.Compare(a.Service, b.Service); c != 0 {
			return c
		}
		return strings.Compare(a.Condition, b.Condition)
	})
	return out
}

// SortDependsOnLabel returns the label value with its entries sorted, so equal
// dependencies give equal text (used by the Docker description).
func SortDependsOnLabel(v string) string {
	if v == "" {
		return v
	}
	parts := strings.Split(v, ",")
	slices.Sort(parts)
	return strings.Join(parts, ",")
}
