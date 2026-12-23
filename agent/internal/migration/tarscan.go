package migration

import (
	"archive/tar"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"path"
	"slices"
	"strings"

	"github.com/distribution/reference"
)

// Import, pass 1 (phase 2 design, agent point 16): "docker load" applies the names written
// in the tarball. The classic store reads manifest.json (RepoTags) and the legacy
// "repositories" file; the containerd store reads index.json (the annotations
// io.containerd.image.name and org.opencontainers.image.ref.name) (Docker image save/load
// reference: https://docs.docker.com/reference/cli/docker/image/save/, OCI image layout:
// https://github.com/opencontainers/image-spec/blob/v1.1.1/image-layout.md, annotations:
// .../annotations.md). Only these three files are read; the rest of the tar is counted and
// hashed, never stored. An archive that spells one of them in another way, gives it twice or as a
// link is refused: the Engine would read names this scan does not see (28.0.4 and 29.10.0 load
// "././manifest.json").
//
// The same files name the image itself. Its id on a node depends on the image store: the
// classic store uses the digest of the image's configuration (manifest.json "Config"), the
// containerd store the digest of its manifest or index (index.json "manifests[].digest"); both
// are in the tar of either store (go-it-migration-cross, 28.0.4 and 29.10.0). So an image
// already on this node is the tar's image when its id is one of the two (ImageIDs). The reverse
// does not hold: an image built on the containerd store that went through a classic one comes
// back with another manifest, and counts as another image (it needs replace_tag).

const maxMetaFile = 4 << 20

// TarScan is what pass 1 learned.
type TarScan struct {
	Bytes  uint64
	SHA256 string
	Names  []string // familiar references ("example/app:1"), sorted, unique
	// ImageIDs are the ids this image has on a node, one per image store ("sha256:<hex>").
	// Empty when the tar holds more than one image.
	ImageIDs []string
}

type countingReader struct {
	r io.Reader
	n uint64
	h interface{ Write([]byte) (int, error) }
}

func (c *countingReader) Read(p []byte) (int, error) {
	n, err := c.r.Read(p)
	if n > 0 {
		c.n += uint64(n)
		_, _ = c.h.Write(p[:n])
	}
	return n, err
}

// ScanImageTar reads an image tar to its end. The byte count and sha256 cover the whole
// stream, also when the tar is malformed (the error says so).
func ScanImageTar(r io.Reader) (TarScan, error) {
	h := sha256.New()
	cr := &countingReader{r: r, h: h}
	names, ids, err := tarNames(cr)
	_, _ = io.Copy(io.Discard, cr) // the end blocks and padding count too
	out := TarScan{Bytes: cr.n, SHA256: hex.EncodeToString(h.Sum(nil)), Names: names, ImageIDs: ids}
	return out, err
}

// configDigest reads the image id of the classic store from the "Config" path of
// manifest.json: "blobs/sha256/<hex>" (OCI layout) or "<hex>.json" (older archives).
func configDigest(file string) string {
	hx := strings.TrimSuffix(strings.TrimPrefix(file, "blobs/sha256/"), ".json")
	if !sha256Pattern.MatchString(hx) {
		return ""
	}
	return "sha256:" + hx
}

func tarNames(r io.Reader) ([]string, []string, error) {
	var configs, manifests []string
	tr := tar.NewReader(r)
	var names []string
	add := func(raw string) {
		n := normalizeRef(raw)
		if !slices.Contains(names, n) {
			names = append(names, n)
		}
	}
	seen := map[string]bool{}
	for {
		hdr, err := tr.Next()
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			return nil, nil, err
		}
		// The Engine cleans the names, follows links and lets a later entry replace an earlier one.
		// So a metadata file counts under any spelling and in any folder (a link can lead back to the
		// top), and must be exactly one plain file of its own name.
		name := path.Base(path.Clean("/" + hdr.Name))
		if name != "manifest.json" && name != "index.json" && name != "repositories" {
			continue
		}
		if hdr.Typeflag != tar.TypeReg || hdr.Name != name && hdr.Name != "./"+name || seen[name] {
			return nil, nil, errors.New("metadata file not plain, or twice")
		}
		seen[name] = true
		if hdr.Size > maxMetaFile {
			return nil, nil, errors.New("metadata file too large")
		}
		b, err := io.ReadAll(io.LimitReader(tr, maxMetaFile))
		if err != nil {
			return nil, nil, err
		}
		switch name {
		case "manifest.json":
			var m []struct {
				Config   string   `json:"Config"`
				RepoTags []string `json:"RepoTags"`
			}
			if json.Unmarshal(b, &m) != nil {
				return nil, nil, errors.New("manifest.json unreadable")
			}
			for _, e := range m {
				configs = append(configs, configDigest(e.Config))
				for _, t := range e.RepoTags {
					add(t)
				}
			}
		case "index.json":
			var ix struct {
				Manifests []struct {
					Digest      string            `json:"digest"`
					Annotations map[string]string `json:"annotations"`
				} `json:"manifests"`
			}
			if json.Unmarshal(b, &ix) != nil {
				return nil, nil, errors.New("index.json unreadable")
			}
			for _, m := range ix.Manifests {
				if !slices.Contains(manifests, m.Digest) { // one entry per name of the same image
					manifests = append(manifests, m.Digest)
				}
				if n := m.Annotations["io.containerd.image.name"]; n != "" {
					add(n)
				}
				// A bare tag ("1") is applied with the image name above; a full name alone counts.
				if n := m.Annotations["org.opencontainers.image.ref.name"]; strings.ContainsAny(n, "/:@") {
					add(n)
				}
			}
		case "repositories":
			var repos map[string]map[string]string
			if json.Unmarshal(b, &repos) != nil {
				return nil, nil, errors.New("repositories unreadable")
			}
			for repo, tags := range repos {
				for tag := range tags {
					add(repo + ":" + tag)
				}
			}
		}
	}
	if !seen["manifest.json"] && !seen["index.json"] {
		return nil, nil, errors.New("no metadata file")
	}
	slices.Sort(names)
	var ids []string
	if len(configs) == 1 && len(manifests) <= 1 {
		for _, id := range append(configs, manifests...) {
			if strings.HasPrefix(id, "sha256:") && imageIDPattern.MatchString(id) {
				ids = append(ids, id)
			}
		}
	}
	return names, ids, nil
}

// normalizeRef gives the familiar form of a reference with its tag ("nginx" ->
// "nginx:latest", "docker.io/library/nginx:1" -> "nginx:1"); an unparsable one is kept
// as is, so it never matches an expected reference by accident.
func normalizeRef(s string) string {
	n, err := reference.ParseNormalizedNamed(s)
	if err != nil {
		return "!" + s
	}
	return reference.FamiliarString(reference.TagNameOnly(n))
}
