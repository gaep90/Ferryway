package inventory

import (
	"path/filepath"
	"strings"
)

// DefaultDockerRootDir is used when docker info gives no DockerRootDir.
const DefaultDockerRootDir = "/var/lib/docker"

// ContainerdRootDir is the data directory of containerd, which holds the image
// content and snapshots when Docker uses the containerd image store. It is not a
// system folder (owner decision of 11 Dec): a bind on it is listed and copied
// like any other. It is only kept away from the definition helper
// (HelperRefused), and a restore never writes the directory nor anything below
// it (restore.protectedPath).
const ContainerdRootDir = "/var/lib/containerd"

// Fixed list of system paths (specification, "cartelle in bind"; stage 4 design).
var (
	systemExact = []string{
		"/",
		"/etc/localtime", "/etc/timezone", "/etc/hosts", "/etc/hostname", "/etc/resolv.conf",
	}
	// "/run" covers the Docker socket (/var/run is read as /run).
	systemTree = []string{"/proc", "/sys", "/dev", "/run"}
)

// SystemPath reports whether a bind source is on the fixed exclusion list and
// which entry matched. dockerRoot is DockerRootDir from docker info.
func SystemPath(source, dockerRoot string) (bool, string) {
	if source == "" {
		return false, ""
	}
	p := cleanHostPath(source)
	for _, e := range systemExact {
		if p == e {
			return true, e
		}
	}
	for _, e := range systemTree {
		if within(p, e) {
			return true, e
		}
	}
	root := DefaultDockerRootDir
	if dockerRoot != "" {
		root = cleanHostPath(dockerRoot)
	}
	if root != "/" && within(p, root) {
		return true, root
	}
	return false, ""
}

// HelperRefused reports whether a directory must never be mounted into the
// definition helper, which can read any file in what it mounts: a system path
// (with the node's real DockerRootDir), containerd's data directory, or a
// directory that holds any of them (/var holds /var/lib/docker, /etc holds
// /etc/hosts), since a bind mount exposes everything below it. The check is
// lexical: the agent cannot see the host's file system, so a host symlink is
// resolved by the Engine only.
func HelperRefused(dir, dockerRoot string) bool {
	if sys, _ := SystemPath(dir, dockerRoot); sys {
		return true
	}
	p := cleanHostPath(dir)
	if within(p, ContainerdRootDir) {
		return true
	}
	root := DefaultDockerRootDir
	if dockerRoot != "" {
		root = cleanHostPath(dockerRoot)
	}
	entries := append([]string{root, ContainerdRootDir}, systemTree...)
	for _, e := range append(entries, systemExact...) {
		if e != "/" && within(e, p) { // "/" itself is refused by SystemPath above
			return true
		}
	}
	return false
}

// cleanHostPath cleans a host path and reads a leading /var/run as /run.
func cleanHostPath(p string) string {
	p = filepath.Clean(p)
	if p == "/var/run" || strings.HasPrefix(p, "/var/run/") {
		p = "/run" + strings.TrimPrefix(p, "/var/run")
	}
	return p
}

// within reports whether p is dir or below it (siblings such as /process do not match /proc).
func within(p, dir string) bool {
	return p == dir || strings.HasPrefix(p, dir+"/")
}
