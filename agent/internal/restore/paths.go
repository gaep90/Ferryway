package restore

import (
	"path/filepath"
	"slices"
	"strings"

	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// Host path rules (docs/dev/stage10-design.md, resolved points 19 and 23). A restore runs
// restic with --delete, the Compose route writes files, and a recreated container gets
// its binds: every host path that comes from the copy is checked here, lexically first
// and again on its real path once the probe has resolved symlinks (resolved point 25).

// standardDirs are top-level directories of the host never written as a whole.
var standardDirs = []string{"/bin", "/boot", "/etc", "/home", "/lib", "/lib32", "/lib64", "/libx32", "/media", "/mnt",
	"/opt", "/root", "/sbin", "/snap", "/srv", "/tmp", "/usr", "/var"}

// deniedTrees are never written, nor anything below them: the operating system, its
// package databases, and the /etc directories whose content runs as root or decides
// who is root (boot, cron, init, login, sudo, package hooks, network hooks, kernel and
// module settings, trust stores, the Docker and containerd configuration).
var deniedTrees = []string{
	"/bin", "/boot", "/lib", "/lib32", "/lib64", "/libx32", "/sbin", "/snap", "/usr",
	"/var/lib/apk", "/var/lib/apt", "/var/lib/dnf", "/var/lib/dpkg", "/var/lib/flatpak", "/var/lib/pacman",
	"/var/lib/rpm", "/var/lib/snapd", "/var/lib/systemd", "/var/lib/yum",
	"/etc/X11", "/etc/acpi", "/etc/alternatives", "/etc/apk", "/etc/apparmor", "/etc/apparmor.d", "/etc/apt",
	"/etc/bash_completion.d", "/etc/binfmt.d", "/etc/ca-certificates", "/etc/conf.d", "/etc/containerd", "/etc/cron.d",
	"/etc/cron.daily", "/etc/cron.hourly", "/etc/cron.monthly", "/etc/cron.weekly", "/etc/crontabs", "/etc/default",
	"/etc/depmod.d", "/etc/dhcp", "/etc/dnf", "/etc/docker", "/etc/doas.d", "/etc/dracut.conf.d", "/etc/environment.d",
	"/etc/grub.d", "/etc/init", "/etc/init.d", "/etc/initramfs-tools", "/etc/kernel", "/etc/ld.so.conf.d",
	"/etc/local.d", "/etc/logrotate.d", "/etc/modprobe.d", "/etc/modules-load.d", "/etc/netplan", "/etc/network",
	"/etc/NetworkManager", "/etc/pacman.d", "/etc/pam.d", "/etc/periodic", "/etc/pki", "/etc/polkit-1", "/etc/ppp",
	"/etc/profile.d", "/etc/rc.d", "/etc/rc0.d", "/etc/rc1.d", "/etc/rc2.d", "/etc/rc3.d", "/etc/rc4.d", "/etc/rc5.d",
	"/etc/rc6.d", "/etc/rcS.d", "/etc/runit", "/etc/security", "/etc/selinux", "/etc/ssh", "/etc/ssl", "/etc/sudoers.d",
	"/etc/sv", "/etc/sysconfig", "/etc/sysctl.d", "/etc/systemd", "/etc/tmpfiles.d", "/etc/udev", "/etc/update-motd.d",
	"/etc/yum", "/etc/yum.repos.d", "/etc/zypp",
}

// varAllowed are the only trees below /var a restore may write.
var varAllowed = []string{"/var/lib", "/var/opt", "/var/www"}

// protectedPath reports whether a directory may not be written by a restore (bind
// folder, device of a bind-backed volume, Compose working directory and file folders)
// nor bound read-write into a recreated container:
//   - the stage 4 system list (/, /proc, /sys, /dev, /run, the Docker data, a few /etc
//     files) and any directory that contains the Docker or containerd data (e.g. /var/lib);
//   - containerd's data directory and anything below it: a backup may copy a bind on it
//     (owner decision of 11 Dec), but its image content and snapshots serve every
//     container of the node, so a restore never writes there (mode 2 restores it into a
//     new volume);
//   - a standard top-level directory itself (/etc, /srv, /home, ...);
//   - a denied tree (the operating system, package databases, sensitive /etc folders);
//   - below /var, anything but /var/lib/<app>, /var/opt/<app> and /var/www/<site>;
//   - a home directory itself (/root, /home/<user>), its hidden entries and its bin
//     folder (on the login PATH).
//
// Subdirectories such as /etc/<app>, /srv/<app>, /opt/<app>, /mnt/<disk>,
// /home/<user>/<folder> and any non-standard top-level directory (/data, /volume1) stay
// allowed. The list is best effort: the trust boundary is in the specification's
// operation rules, this only removes the obvious ways to take over the node.
func protectedPath(p, dockerRoot string) bool {
	p = runPath(filepath.Clean(p))
	if sys, _ := inventory.SystemPath(p, dockerRoot); sys || slices.Contains(standardDirs, p) {
		return true
	}
	if dockerRoot == "" {
		dockerRoot = inventory.DefaultDockerRootDir
	}
	for _, d := range []string{dockerRoot, inventory.ContainerdRootDir} {
		if within(d, p) {
			return true
		}
	}
	if within(p, inventory.ContainerdRootDir) {
		return true
	}
	if slices.ContainsFunc(deniedTrees, func(d string) bool { return within(p, d) }) {
		return true
	}
	if within(p, "/var") {
		ok := slices.ContainsFunc(varAllowed, func(d string) bool { return p != d && within(p, d) })
		if !ok {
			return true
		}
	}
	return homeProtected(p)
}

// runPath reads a leading /var/run as /run (a symlink on current distributions).
func runPath(p string) string {
	if p == "/var/run" || strings.HasPrefix(p, "/var/run/") {
		return "/run" + strings.TrimPrefix(p, "/var/run")
	}
	return p
}

// homeProtected: /root and /home/<user> themselves, their hidden entries and bin.
func homeProtected(p string) bool {
	var rest string
	switch {
	case within(p, "/root"):
		rest = strings.TrimPrefix(strings.TrimPrefix(p, "/root"), "/")
	case within(p, "/home"):
		r := strings.TrimPrefix(strings.TrimPrefix(p, "/home"), "/")
		_, rest, _ = strings.Cut(r, "/")
		if r == "" {
			return true
		}
	default:
		return false
	}
	if rest == "" {
		return true
	}
	first, _, _ := strings.Cut(rest, "/")
	return strings.HasPrefix(first, ".") || first == "bin"
}

// readOnlyAllowed are system files a recreated container may bind read-only.
var readOnlyAllowed = []string{"/etc/localtime", "/etc/timezone", "/etc/hosts", "/etc/hostname", "/etc/resolv.conf"}

// bindRefused applies the host-access rule to one host path bound into a recreated
// container (or used as the device of a bind-backed volume). It returns "" when the bind
// is allowed, else a short reason. Read-only binds may read anything but the system
// list (/proc gives /proc/<pid>/root, /run and the socket give the Engine) and the
// directories that contain the Docker or containerd data; read-write ones follow
// protectedPath. socket is the host path of the Docker socket the agent uses.
func bindRefused(p string, readOnly bool, dockerRoot, socket string) string {
	if !isAbsClean(p) {
		return "path"
	}
	np := runPath(p)
	for _, s := range []string{runPath(socket), "/run/docker.sock", "/run/containerd/containerd.sock"} {
		if s != "" && (within(np, s) || within(s, np)) {
			return "docker socket"
		}
	}
	if !readOnly {
		if protectedPath(p, dockerRoot) {
			return "system path"
		}
		return ""
	}
	if slices.Contains(readOnlyAllowed, p) {
		return ""
	}
	if sys, _ := inventory.SystemPath(p, dockerRoot); sys {
		return "system path"
	}
	if dockerRoot == "" {
		dockerRoot = inventory.DefaultDockerRootDir
	}
	for _, d := range []string{dockerRoot, inventory.ContainerdRootDir} {
		if within(d, p) {
			return "system path"
		}
	}
	return ""
}

// hostPathOK checks a host path from the copy before anything is written there:
// absolute, clean, no ':' or ',' (legacy bind syntax), not protected.
func hostPathOK(p, dockerRoot string) error {
	if !isAbsClean(p) || p == "/" || strings.ContainsAny(p, ":,\x00") {
		return fail(agentv1.RestoreFailure_RESTORE_FAILURE_UNSUPPORTED_PATH, p)
	}
	if protectedPath(p, dockerRoot) {
		return fail(agentv1.RestoreFailure_RESTORE_FAILURE_SYSTEM_PATH, p)
	}
	return nil
}

// bindDevice returns the host directory of a bind-backed local volume ("" otherwise):
// driver local with a device and o=bind (or rbind), whatever the type option says.
func bindDevice(driver string, opts map[string]string) string {
	if driverName(driver) != "local" || opts["device"] == "" || !hasBindOption(opts["o"]) {
		return ""
	}
	return opts["device"]
}
