// Command ferryway-nfs lets rclone use an NFS share without mounting it: it speaks SFTP on its
// standard input and output, and NFS on the network with the userspace library libnfs. The
// central runs without privileges, so it cannot mount anything itself.
//
// rclone starts it in place of ssh (option "ssh" of its sftp backend). Settings, all from the
// environment: FERRYWAY_NFS_HOST, FERRYWAY_NFS_EXPORT, FERRYWAY_NFS_UID, FERRYWAY_NFS_GID (the
// user the server sees) and FERRYWAY_NFS_VERSION (3 or 4; empty tries both).
package main

/*
#cgo LDFLAGS: -lnfs
#include <stdlib.h>
#include <signal.h>
#include <pthread.h>
#include <fcntl.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <nfsc/libnfs.h>
static void sig_block(void) { sigset_t s; sigfillset(&s); pthread_sigmask(SIG_BLOCK, &s, NULL); }
static void sig_unblock(void) { sigset_t s; sigfillset(&s); pthread_sigmask(SIG_UNBLOCK, &s, NULL); }
*/
import "C"

import (
	"errors"
	"fmt"
	"io"
	"os"
	"runtime"
	"sort"
	"strconv"
	"sync"
	"syscall"
	"time"
	"unsafe"

	"github.com/pkg/sftp"
)

// server is one mounted share.
type server struct {
	mu         sync.Mutex
	c          *C.struct_nfs_context
	dead       error // the connection is lost: every request answers with this
	rmax, wmax int   // largest read and write the server takes
}

// lock: one libnfs call at a time, with signals blocked on this thread: libnfs 5.0.2 fails the whole
// connection when poll() returns EINTR, and the Go scheduler signals its threads (SIGURG).
func (s *server) lock()   { s.mu.Lock(); runtime.LockOSThread(); C.sig_block() }
func (s *server) unlock() { C.sig_unblock(); runtime.UnlockOSThread(); s.mu.Unlock() }

// limit is the size of one request: what the server said, within reason. libnfs 5.0.2 does not
// learn it on version 4 (0), and a server closes the connection on a larger one: Linux takes
// 64 KiB with 450 MB of memory, 32 KiB with 128 MB.
func limit(v C.uint64_t) int {
	if v == 0 {
		return 32 << 10
	}
	return min(max(int(v), 4096), 1<<20)
}

func env(k string, d int) int {
	if v, err := strconv.Atoi(os.Getenv(k)); err == nil {
		return v
	}
	return d
}

// fail turns a libnfs result into an error; connection-level errors poison the session, so that
// rclone starts a new helper (no silent reconnect).
func (s *server) fail(op string, rc C.int) error {
	e := syscall.Errno(-rc)
	msg := C.GoString(C.nfs_get_error(s.c))
	switch e {
	case syscall.ENOENT:
		return os.ErrNotExist
	case syscall.EACCES, syscall.EPERM, syscall.EEXIST, syscall.ENOTDIR, syscall.EISDIR, syscall.ENOTEMPTY,
		syscall.ENOSPC, syscall.EDQUOT, syscall.EROFS, syscall.EINVAL, syscall.ENAMETOOLONG, syscall.ESTALE, syscall.EFBIG:
		return fmt.Errorf("nfs %s: %v (%s)", op, e, msg)
	}
	s.dead = fmt.Errorf("nfs %s: connection lost: %v (%s)", op, e, msg)
	fmt.Fprintln(os.Stderr, "ferryway-nfs:", s.dead)
	time.AfterFunc(500*time.Millisecond, func() { os.Exit(1) })
	return s.dead
}

func (s *server) path(op, p string, f func(*C.char) C.int) error {
	c := C.CString(p)
	defer C.free(unsafe.Pointer(c))
	s.lock()
	defer s.unlock()
	if s.dead != nil {
		return s.dead
	}
	if rc := f(c); rc < 0 {
		return s.fail(op, rc)
	}
	return nil
}

// extent is a write not sent yet.
type extent struct {
	off int64
	b   []byte
}

// file gathers small writes: each NFS write waits for an answer.
type file struct {
	s     *server
	fh    *C.struct_nfsfh
	mu    sync.Mutex
	pend  []extent
	n     int
	err   error
	wrote bool
}

func (f *file) ReadAt(p []byte, off int64) (int, error) {
	f.s.lock()
	defer f.s.unlock()
	if f.s.dead != nil {
		return 0, f.s.dead
	}
	n := 0
	for n < len(p) { // one RPC per call: libnfs 5.0.2 does not split on v4
		c := min(len(p)-n, f.s.rmax)
		rc := C.nfs_pread(f.s.c, f.fh, C.uint64_t(off+int64(n)), C.uint64_t(c), unsafe.Pointer(&p[n]))
		if rc < 0 {
			return n, f.s.fail("read", rc)
		}
		if rc == 0 {
			return n, io.EOF
		}
		n += int(rc)
	}
	return n, nil
}

// writeAll: caller holds s.mu
func (f *file) writeAll(off int64, b []byte) error {
	for len(b) > 0 {
		c := min(len(b), f.s.wmax)
		rc := C.nfs_pwrite(f.s.c, f.fh, C.uint64_t(off), C.uint64_t(c), unsafe.Pointer(&b[0]))
		if rc < 0 {
			return f.s.fail("write", rc)
		}
		if rc == 0 {
			return errors.New("nfs write: no progress")
		}
		b, off = b[rc:], off+int64(rc)
	}
	return nil
}

func (f *file) flush() error {
	if f.err != nil || len(f.pend) == 0 {
		return f.err
	}
	sort.Slice(f.pend, func(i, j int) bool { return f.pend[i].off < f.pend[j].off })
	for i := 0; i < len(f.pend); {
		off, buf := f.pend[i].off, f.pend[i].b
		for i++; i < len(f.pend) && f.pend[i].off == off+int64(len(buf)); i++ {
			buf = append(buf, f.pend[i].b...)
		}
		f.s.lock()
		if f.s.dead != nil {
			f.err = f.s.dead
		} else {
			f.err = f.writeAll(off, buf)
		}
		f.s.unlock()
		if f.err != nil {
			return f.err
		}
	}
	f.pend, f.n = nil, 0
	return nil
}

func (f *file) WriteAt(p []byte, off int64) (int, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.err != nil {
		return 0, f.err
	}
	f.pend = append(f.pend, extent{off, append([]byte(nil), p...)})
	f.n += len(p)
	f.wrote = true
	if f.n >= 4<<20 {
		if err := f.flush(); err != nil {
			return 0, err
		}
	}
	return len(p), nil
}

func (f *file) Close() error {
	f.mu.Lock()
	defer f.mu.Unlock()
	err := f.flush()
	f.s.lock()
	defer f.s.unlock()
	if f.s.dead != nil {
		return f.s.dead
	}
	if f.wrote && err == nil {
		if rc := C.nfs_fsync(f.s.c, f.fh); rc < 0 {
			err = f.s.fail("commit", rc)
		}
	}
	if f.s.dead != nil {
		return f.s.dead
	}
	if rc := C.nfs_close(f.s.c, f.fh); rc < 0 && err == nil {
		err = f.s.fail("close", rc)
	}
	return err
}

func (s *server) open(p string, flags int) (*file, error) {
	f := &file{s: s}
	err := s.path("open", p, func(c *C.char) C.int { return C.nfs_open2(s.c, c, C.int(flags), 0o600, &f.fh) })
	if err != nil {
		return nil, err
	}
	return f, nil
}

func (s *server) Fileread(r *sftp.Request) (io.ReaderAt, error) {
	f, err := s.open(r.Filepath, os.O_RDONLY)
	if err != nil {
		return nil, err
	}
	return f, nil
}

func (s *server) Filewrite(r *sftp.Request) (io.WriterAt, error) {
	// Unstable writes, COMMIT in Close. libnfs never compares the COMMIT verifier: safe only because
	// autoreconnect is off (a server restart breaks the connection, which fails the file).
	// O_CREATE alone is broken on v4 (always EXCLUSIVE4, mode lost): open first, then create+chmod.
	base := os.O_WRONLY
	pf := r.Pflags()
	flags := base
	if pf.Trunc {
		flags |= os.O_TRUNC
	}
	f, err := (*file)(nil), error(os.ErrNotExist)
	if !pf.Excl {
		f, err = s.open(r.Filepath, flags)
	}
	if errors.Is(err, os.ErrNotExist) && pf.Creat {
		if f, err = s.open(r.Filepath, base|os.O_CREATE|os.O_EXCL); err == nil {
			s.lock()
			if rc := C.nfs_fchmod(s.c, f.fh, 0o600); rc < 0 {
				err = s.fail("chmod", rc)
			}
			s.unlock()
		}
	}
	if err != nil {
		return nil, err
	}
	return f, nil
}

func (s *server) PosixRename(r *sftp.Request) error {
	t := C.CString(r.Target)
	defer C.free(unsafe.Pointer(t))
	return s.path("rename", r.Filepath, func(c *C.char) C.int { return C.nfs_rename(s.c, c, t) })
}

func (s *server) Filecmd(r *sftp.Request) error {
	switch r.Method {
	case "Rename":
		return s.PosixRename(r)
	case "Remove":
		return s.path("unlink", r.Filepath, func(c *C.char) C.int { return C.nfs_unlink(s.c, c) })
	case "Rmdir":
		return s.path("rmdir", r.Filepath, func(c *C.char) C.int { return C.nfs_rmdir(s.c, c) })
	case "Mkdir":
		return s.path("mkdir", r.Filepath, func(c *C.char) C.int { return C.nfs_mkdir2(s.c, c, 0o700) })
	case "Setstat":
		return nil // rclone sets no times (SET_MODTIME=false); the server decides the modes
	}
	return sftp.ErrSSHFxOpUnsupported
}

func (s *server) StatVFS(r *sftp.Request) (*sftp.StatVFS, error) {
	var v C.struct_nfs_statvfs_64
	if err := s.path("statfs", r.Filepath, func(c *C.char) C.int { return C.nfs_statvfs64(s.c, c, &v) }); err != nil {
		return nil, err
	}
	return &sftp.StatVFS{Bsize: uint64(v.f_bsize), Frsize: uint64(v.f_frsize), Blocks: uint64(v.f_blocks), Bfree: uint64(v.f_bfree),
		Bavail: uint64(v.f_bavail), Files: uint64(v.f_files), Ffree: uint64(v.f_ffree), Favail: uint64(v.f_favail), Namemax: 255}, nil
}

type info struct {
	name string
	size int64
	mode os.FileMode
	mt   time.Time
}

func (i info) Name() string       { return i.name }
func (i info) Size() int64        { return i.size }
func (i info) Mode() os.FileMode  { return i.mode }
func (i info) ModTime() time.Time { return i.mt }
func (i info) IsDir() bool        { return i.mode.IsDir() }
func (i info) Sys() any           { return nil }

func mk(name string, mode uint32, dir bool, size uint64, mt int64) info {
	m := os.FileMode(mode & 0o777)
	if dir {
		m |= os.ModeDir
	}
	return info{name, int64(size), m, time.Unix(mt, 0)}
}

type list []os.FileInfo

func (l list) ListAt(o []os.FileInfo, off int64) (int, error) {
	if off >= int64(len(l)) {
		return 0, io.EOF
	}
	n := copy(o, l[off:])
	if n < len(o) {
		return n, io.EOF
	}
	return n, nil
}

func (s *server) Filelist(r *sftp.Request) (sftp.ListerAt, error) {
	if r.Method != "List" {
		var st C.struct_nfs_stat_64
		if err := s.path("stat", r.Filepath, func(c *C.char) C.int { return C.nfs_stat64(s.c, c, &st) }); err != nil {
			return nil, err
		}
		return list{mk(r.Filepath, uint32(st.nfs_mode), st.nfs_mode&C.S_IFMT == C.S_IFDIR, uint64(st.nfs_size), int64(st.nfs_mtime))}, nil
	}
	var out list
	err := s.path("readdir", r.Filepath, func(c *C.char) C.int {
		var d *C.struct_nfsdir
		if rc := C.nfs_opendir(s.c, c, &d); rc < 0 {
			return rc
		}
		defer C.nfs_closedir(s.c, d)
		for e := C.nfs_readdir(s.c, d); e != nil; e = C.nfs_readdir(s.c, d) {
			if n := C.GoString(e.name); n != "." && n != ".." {
				out = append(out, mk(n, uint32(e.mode), e._type == 2, uint64(e.size), int64(e.mtime.tv_sec)))
			}
		}
		return 0
	})
	return out, err
}

// mount connects to the share. Without a version it tries 3, which has no lease to keep and
// tells its limits, then 4, for the servers that offer only that; the first error is the one told.
func mount() (*C.struct_nfs_context, error) {
	versions := []int{3, 4}
	if v := env("FERRYWAY_NFS_VERSION", 0); v != 0 {
		versions = []int{v}
	}
	host, export := C.CString(os.Getenv("FERRYWAY_NFS_HOST")), C.CString(os.Getenv("FERRYWAY_NFS_EXPORT"))
	defer C.free(unsafe.Pointer(host))
	defer C.free(unsafe.Pointer(export))
	var first error
	for _, v := range versions {
		c := C.nfs_init_context()
		C.nfs_set_version(c, C.int(v))
		// A server that restarts may lose writes it had not stored yet, and libnfs would not
		// notice after a silent reconnection.
		C.nfs_set_autoreconnect(c, 0)
		C.nfs_set_dircache(c, 0)
		C.nfs_set_uid(c, C.int(env("FERRYWAY_NFS_UID", os.Getuid())))
		C.nfs_set_gid(c, C.int(env("FERRYWAY_NFS_GID", os.Getgid())))
		C.nfs_set_timeout(c, C.int(env("FERRYWAY_NFS_TIMEOUT_MS", 15000)))
		rc := C.nfs_mount(c, host, export)
		if rc >= 0 {
			return c, nil
		}
		err := fmt.Errorf("nfs mount: %v (%s)", syscall.Errno(-rc), C.GoString(C.nfs_get_error(c)))
		C.nfs_destroy_context(c)
		if first == nil {
			first = err
		}
	}
	return nil, first
}

type stdio struct{}

func (stdio) Read(p []byte) (int, error)  { return os.Stdin.Read(p) }
func (stdio) Write(p []byte) (int, error) { return os.Stdout.Write(p) }
func (stdio) Close() error                { return os.Stdout.Close() }

func main() {
	s := &server{}
	s.lock()
	s.c, s.dead = mount()
	if s.dead != nil {
		// Answer for a moment, so that the reason reaches rclone's message; then end, or a
		// long-lived rclone would keep using this session.
		time.AfterFunc(2*time.Second, func() { os.Exit(1) })
		fmt.Fprintln(os.Stderr, "ferryway-nfs:", s.dead)
	} else {
		s.rmax, s.wmax = limit(C.nfs_get_readmax(s.c)), limit(C.nfs_get_writemax(s.c))
	}
	s.unlock()
	rs := sftp.NewRequestServer(stdio{}, sftp.Handlers{FileGet: s, FilePut: s, FileCmd: s, FileList: s}, sftp.WithRSMaxTxPacket(255*1024))
	if err := rs.Serve(); err != nil && !errors.Is(err, io.EOF) {
		fmt.Fprintln(os.Stderr, "ferryway-nfs:", err)
		os.Exit(1)
	}
	if s.dead == nil {
		C.nfs_umount(s.c)
	}
}
