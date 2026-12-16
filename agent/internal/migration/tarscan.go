package migration

import (
	"archive/tar"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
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
// hashed, never stored.

const maxMetaFile = 4 << 20

// TarScan is what pass 1 learned.
type TarScan struct {
	Bytes  uint64
	SHA256 string
	Names  []string // familiar references ("example/app:1"), sorted, unique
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
	names, err := tarNames(cr)
	_, _ = io.Copy(io.Discard, cr) // the end blocks and padding count too
	out := TarScan{Bytes: cr.n, SHA256: hex.EncodeToString(h.Sum(nil)), Names: names}
	return out, err
}

func tarNames(r io.Reader) ([]string, error) {
	tr := tar.NewReader(r)
	var names []string
	add := func(raw string) {
		n := normalizeRef(raw)
		if !slices.Contains(names, n) {
			names = append(names, n)
		}
	}
	seen := false
	for {
		hdr, err := tr.Next()
		if errors.Is(err, io.EOF) {
			break
		}
		if err != nil {
			return nil, err
		}
		seen = true
		name := strings.TrimPrefix(hdr.Name, "./")
		if hdr.Typeflag != tar.TypeReg || (name != "manifest.json" && name != "index.json" && name != "repositories") {
			continue
		}
		if hdr.Size > maxMetaFile {
			return nil, errors.New("metadata file too large")
		}
		b, err := io.ReadAll(io.LimitReader(tr, maxMetaFile))
		if err != nil {
			return nil, err
		}
		switch name {
		case "manifest.json":
			var m []struct {
				RepoTags []string `json:"RepoTags"`
			}
			if json.Unmarshal(b, &m) != nil {
				return nil, errors.New("manifest.json unreadable")
			}
			for _, e := range m {
				for _, t := range e.RepoTags {
					add(t)
				}
			}
		case "index.json":
			var ix struct {
				Manifests []struct {
					Annotations map[string]string `json:"annotations"`
				} `json:"manifests"`
			}
			if json.Unmarshal(b, &ix) != nil {
				return nil, errors.New("index.json unreadable")
			}
			for _, m := range ix.Manifests {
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
				return nil, errors.New("repositories unreadable")
			}
			for repo, tags := range repos {
				for tag := range tags {
					add(repo + ":" + tag)
				}
			}
		}
	}
	if !seen {
		return nil, errors.New("empty tar")
	}
	slices.Sort(names)
	return names, nil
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
