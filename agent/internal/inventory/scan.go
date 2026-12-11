// Package inventory collects the node inventory: containers grouped into stacks
// (one per Compose project, one per standalone container), volumes, networks and
// the images the containers use. Ferryway's own containers are left out, and bind
// sources on the fixed system list are flagged.
//
// Behaviour checked in spikes/stage4: K1 (Compose labels), K4 (mounts, volume
// options), K5 (image Identity), K7/K8 (API 1.48 on Engine 28).
package inventory

import (
	"context"
	"encoding/json"
	"fmt"
	"slices"
	"strings"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/client"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// API is the subset of the Docker client used by the inventory and the
// definition read (an interface for tests). Only options available at API 1.48
// are used.
type API interface {
	ContainerList(ctx context.Context, options client.ContainerListOptions) (client.ContainerListResult, error)
	ContainerInspect(ctx context.Context, id string, options client.ContainerInspectOptions) (client.ContainerInspectResult, error)
	VolumeList(ctx context.Context, options client.VolumeListOptions) (client.VolumeListResult, error)
	VolumeInspect(ctx context.Context, id string, options client.VolumeInspectOptions) (client.VolumeInspectResult, error)
	NetworkList(ctx context.Context, options client.NetworkListOptions) (client.NetworkListResult, error)
	NetworkInspect(ctx context.Context, id string, options client.NetworkInspectOptions) (client.NetworkInspectResult, error)
	ImageInspect(ctx context.Context, id string, options ...client.ImageInspectOption) (client.ImageInspectResult, error)
	Info(ctx context.Context, options client.InfoOptions) (client.SystemInfoResult, error)
	ClientVersion() string
}

// Container is one inspected container.
type Container struct {
	Inspect container.InspectResponse
	Raw     json.RawMessage
	Name    string // without the leading "/"
	Labels  map[string]string
	Compose *agentv1.ComposeLabels // nil without a Compose project label
	Created time.Time
}

// Stack is a group of containers: one Compose project or one standalone container.
type Stack struct {
	Key        string // "compose:<project>" | "container:<name>"
	Kind       agentv1.StackKind
	Name       string
	Containers []*Container // sorted by name
}

// Scan is the grouped container list of the node.
type Scan struct {
	APIVersion string
	Stacks     []*Stack // sorted by key
	// Excluded counts Ferryway containers left out (labelled, or the agent itself).
	Excluded int
	// Own is the agent's own container, nil when it could not be found.
	Own *Container
	// IDNames maps every container ID on the node (excluded ones too) to its name.
	IDNames  map[string]string
	Warnings []string
}

// Stack returns the stack with the given key, or nil.
func (s *Scan) Stack(key string) *Stack {
	i, ok := slices.BinarySearchFunc(s.Stacks, key, func(st *Stack, k string) int { return strings.Compare(st.Key, k) })
	if !ok {
		return nil
	}
	return s.Stacks[i]
}

// Scanner lists and groups the containers of the node.
type Scanner struct {
	API API
	// Hostname returns the agent container's hostname (os.Hostname); by default
	// the first 12 hex characters of its container ID (design D5).
	Hostname func() (string, error)
}

// Warning codes (short, never secrets).
const (
	WarnOwnContainerNotFound = "own_container_not_found"
	WarnAPIBelowMinimum      = "docker_api_below_minimum"
	WarnConfigFilesComma     = "config_files_comma"
	WarnInspectFailed        = "inspect_failed"
)

// Scan lists every container (all=true), inspects each one and groups them.
func (sc *Scanner) Scan(ctx context.Context) (*Scan, error) {
	list, err := sc.API.ContainerList(ctx, client.ContainerListOptions{All: true})
	if err != nil {
		return nil, fmt.Errorf("list containers: %w", err)
	}
	s := &Scan{APIVersion: sc.API.ClientVersion(), IDNames: map[string]string{}}
	var all []*Container
	for _, item := range list.Items {
		r, err := sc.API.ContainerInspect(ctx, item.ID, client.ContainerInspectOptions{})
		if err != nil {
			if ctx.Err() != nil {
				return nil, ctx.Err()
			}
			if !cerrdefs.IsNotFound(err) { // removed between list and inspect: skip silently
				s.Warnings = append(s.Warnings, WarnInspectFailed+":container:"+shortID(item.ID))
			}
			continue
		}
		all = append(all, newContainer(r))
	}
	for _, c := range all {
		s.IDNames[c.Inspect.ID] = c.Name
	}
	s.Own = findOwn(all, sc.Hostname)
	if s.Own == nil {
		s.Warnings = append(s.Warnings, WarnOwnContainerNotFound)
	}
	byKey := map[string]*Stack{}
	commaWarned := map[string]bool{}
	for _, c := range all {
		if _, ok := c.Labels[LabelFerryway]; ok || c == s.Own {
			s.Excluded++
			continue
		}
		key, kind, name := "container:"+c.Name, agentv1.StackKind_STACK_KIND_SINGLE_CONTAINER, c.Name
		if c.Compose != nil {
			key, kind, name = "compose:"+c.Compose.Project, agentv1.StackKind_STACK_KIND_COMPOSE_PROJECT, c.Compose.Project
			if ConfigFilesSplitBroken(c.Compose) && !commaWarned[name] {
				commaWarned[name] = true
				s.Warnings = append(s.Warnings, WarnConfigFilesComma+":"+name)
			}
		}
		st := byKey[key]
		if st == nil {
			st = &Stack{Key: key, Kind: kind, Name: name}
			byKey[key] = st
			s.Stacks = append(s.Stacks, st)
		}
		st.Containers = append(st.Containers, c)
	}
	slices.SortFunc(s.Stacks, func(a, b *Stack) int { return strings.Compare(a.Key, b.Key) })
	for _, st := range s.Stacks {
		slices.SortFunc(st.Containers, func(a, b *Container) int { return strings.Compare(a.Name, b.Name) })
	}
	return s, nil
}

func newContainer(r client.ContainerInspectResult) *Container {
	c := &Container{Inspect: r.Container, Raw: r.Raw, Name: strings.TrimPrefix(r.Container.Name, "/")}
	if r.Container.Config != nil {
		c.Labels = r.Container.Config.Labels
	}
	c.Compose = ParseCompose(c.Labels)
	if t, err := time.Parse(time.RFC3339Nano, r.Container.Created); err == nil {
		c.Created = t
	}
	return c
}

// findOwn finds the agent's container among running containers whose hostname is
// the agent's: the one whose ID starts with the hostname (the default hostname,
// D5), else the only one labelled io.ferryway.component=agent (custom --hostname).
func findOwn(all []*Container, hostname func() (string, error)) *Container {
	if hostname == nil {
		return nil
	}
	h, err := hostname()
	if err != nil || h == "" {
		return nil
	}
	var byLabel []*Container
	for _, c := range all {
		if c.Inspect.Config == nil || c.Inspect.Config.Hostname != h || c.Inspect.State == nil || !c.Inspect.State.Running {
			continue
		}
		if len(h) >= 12 && strings.HasPrefix(c.Inspect.ID, h) {
			return c
		}
		if c.Labels[LabelFerryway] == "agent" {
			byLabel = append(byLabel, c)
		}
	}
	if len(byLabel) == 1 {
		return byLabel[0]
	}
	return nil
}

func shortID(id string) string {
	if len(id) > 12 {
		return id[:12]
	}
	return id
}
