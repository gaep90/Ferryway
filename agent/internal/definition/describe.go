package definition

import (
	"bytes"
	"encoding/json"
	"fmt"
	"slices"
	"strings"

	"ferryway/agent/internal/inventory"
)

// Description input: raw inspect documents as returned by the engine.
type rawObject = map[string]any

// decodeRaw decodes an inspect document keeping numbers exact (json.Number).
func decodeRaw(raw []byte) (rawObject, error) {
	d := json.NewDecoder(bytes.NewReader(raw))
	d.UseNumber()
	var m rawObject
	if err := d.Decode(&m); err != nil {
		return nil, err
	}
	return m, nil
}

// DescribeContainer normalises one container inspect document (stage 4 design,
// "Docker description"): Name, Image, Config (without a Hostname equal to the ID
// prefix, depends_on label sorted, Compose's replace label dropped), HostConfig, and per network IPAMConfig,
// Aliases and DriverOpts. Everything else (Id, Created, State, Path, Args,
// RestartCount, *Path files, Mounts, GraphDriver/Storage, sizes, other
// NetworkSettings) is dropped. Container IDs are then replaced by names.
func DescribeContainer(raw []byte, idNames map[string]string) (rawObject, error) {
	in, err := decodeRaw(raw)
	if err != nil {
		return nil, fmt.Errorf("decode container inspect: %w", err)
	}
	id, _ := in["Id"].(string)
	name, _ := in["Name"].(string)
	out := rawObject{"Name": strings.TrimPrefix(name, "/")}
	if v, ok := in["Image"]; ok {
		out["Image"] = v
	}
	if cfg, ok := in["Config"].(rawObject); ok {
		if h, _ := cfg["Hostname"].(string); h != "" && len(id) >= len(h) && len(h) >= 12 && strings.HasPrefix(id, h) {
			delete(cfg, "Hostname")
		}
		if labels, ok := cfg["Labels"].(rawObject); ok {
			if v, ok := labels[inventory.LabelDependsOn].(string); ok {
				labels[inventory.LabelDependsOn] = inventory.SortDependsOnLabel(v)
			}
			delete(labels, inventory.LabelReplace)
		}
		out["Config"] = cfg
	}
	if hc, ok := in["HostConfig"].(rawObject); ok {
		for _, k := range []string{"NetworkMode", "PidMode", "IpcMode"} {
			if v, ok := hc[k].(string); ok {
				hc[k] = inventory.RewriteContainerRef(v, idNames)
			}
		}
		if vf, ok := hc["VolumesFrom"].([]any); ok {
			for i, e := range vf {
				s, ok := e.(string)
				if !ok {
					continue
				}
				ref, mode, hasMode := strings.Cut(s, ":")
				if n := inventory.NameForID(ref, idNames); n != "" {
					if hasMode {
						n += ":" + mode
					}
					vf[i] = n
				}
			}
		}
		out["HostConfig"] = hc
	}
	if ns, ok := in["NetworkSettings"].(rawObject); ok {
		if nets, ok := ns["Networks"].(rawObject); ok {
			reduced := rawObject{}
			for netName, v := range nets {
				ep, ok := v.(rawObject)
				if !ok {
					continue
				}
				r := rawObject{}
				for _, k := range []string{"IPAMConfig", "Aliases", "DriverOpts"} {
					if x, ok := ep[k]; ok {
						r[k] = x
					}
				}
				reduced[netName] = r
			}
			out["NetworkSettings"] = rawObject{"Networks": reduced}
		}
	}
	return replaceIDs(out, idNames).(rawObject), nil
}

// replaceIDs replaces every string equal to a known container ID or its 12-hex
// prefix (network aliases included) by the container name.
func replaceIDs(v any, idNames map[string]string) any {
	switch x := v.(type) {
	case rawObject:
		for k, e := range x {
			x[k] = replaceIDs(e, idNames)
		}
		return x
	case []any:
		for i, e := range x {
			x[i] = replaceIDs(e, idNames)
		}
		return x
	case string:
		if len(x) == 12 || len(x) == 64 {
			if n := inventory.NameForID(x, idNames); n != "" {
				return n
			}
		}
		return x
	}
	return v
}

// DescribeVolume keeps Name, Driver, Options, Labels and Scope.
func DescribeVolume(raw []byte) (rawObject, error) {
	return pick(raw, "volume", "Name", "Driver", "Options", "Labels", "Scope")
}

// DescribeNetwork keeps Name, Driver, Scope, Internal, Attachable, EnableIPv6,
// IPAM, Options and Labels.
func DescribeNetwork(raw []byte) (rawObject, error) {
	return pick(raw, "network", "Name", "Driver", "Scope", "Internal", "Attachable", "EnableIPv6", "IPAM", "Options", "Labels")
}

func pick(raw []byte, what string, keys ...string) (rawObject, error) {
	in, err := decodeRaw(raw)
	if err != nil {
		return nil, fmt.Errorf("decode %s inspect: %w", what, err)
	}
	out := rawObject{}
	for _, k := range keys {
		if v, ok := in[k]; ok {
			out[k] = v
		}
	}
	return out, nil
}

// Description is the normalised Docker description of a stack.
type Description struct {
	Containers []rawObject
	Volumes    []rawObject
	Networks   []rawObject
}

// Marshal encodes the description as JSON with sorted keys (encoding/json sorts
// map keys), lists sorted by name, UTF-8, no HTML escaping, no trailing newline.
func (d *Description) Marshal() ([]byte, error) {
	byName := func(a, b rawObject) int {
		an, _ := a["Name"].(string)
		bn, _ := b["Name"].(string)
		return strings.Compare(an, bn)
	}
	slices.SortFunc(d.Containers, byName)
	slices.SortFunc(d.Volumes, byName)
	slices.SortFunc(d.Networks, byName)
	doc := rawObject{"containers": nonNil(d.Containers), "volumes": nonNil(d.Volumes), "networks": nonNil(d.Networks)}
	var buf bytes.Buffer
	enc := json.NewEncoder(&buf)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(doc); err != nil {
		return nil, err
	}
	return bytes.TrimSuffix(buf.Bytes(), []byte("\n")), nil
}

func nonNil(s []rawObject) []rawObject {
	if s == nil {
		return []rawObject{}
	}
	return s
}
