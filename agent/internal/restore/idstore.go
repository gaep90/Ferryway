package restore

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"time"
)

// Executed restore ids survive an agent restart (specification, lessons: every operation has
// an id executed once only). A restore.data runs restic restore --delete into live volumes:
// a resent id must never run it a second time. One empty file per id, named by the id's
// SHA-256 (ids are free text up to 128 characters), written before OperationAccepted is sent.
// A record outlives the operation's delivery deadline by far (EXPIRED is checked first), so
// records older than idsKeptFor are removed.
const (
	idsDir     = "restore-ids"
	idsKeptFor = 7 * 24 * time.Hour
	idFilePerm = 0o600
)

func (e *Executor) idFile(id string) string {
	h := sha256.Sum256([]byte(id))
	return filepath.Join(e.StateDir, idsDir, hex.EncodeToString(h[:]))
}

// executedBefore reports whether id was accepted by an earlier run of the agent. Without a
// state directory (unit tests of other operations) only the in-memory set counts.
func (e *Executor) executedBefore(id string) (bool, error) {
	if e.StateDir == "" {
		return false, nil
	}
	_, err := os.Lstat(e.idFile(id))
	if err == nil {
		return true, nil
	}
	if errors.Is(err, fs.ErrNotExist) {
		return false, nil
	}
	return false, err
}

// recordExecuted writes the id's record (synced) and removes the expired ones.
func (e *Executor) recordExecuted(id string) error {
	if e.StateDir == "" {
		return nil
	}
	dir := filepath.Join(e.StateDir, idsDir)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	f, err := os.OpenFile(e.idFile(id), os.O_CREATE|os.O_WRONLY|os.O_EXCL, idFilePerm)
	if err != nil {
		return err
	}
	if err := f.Sync(); err != nil {
		_ = f.Close()
		return err
	}
	if err := f.Close(); err != nil {
		return err
	}
	if d, err := os.Open(dir); err == nil {
		_ = d.Sync()
		_ = d.Close()
	}
	e.pruneExecuted()
	return nil
}

func (e *Executor) pruneExecuted() {
	dir := filepath.Join(e.StateDir, idsDir)
	entries, err := os.ReadDir(dir)
	if err != nil {
		return
	}
	cutoff := e.now().Add(-idsKeptFor)
	for _, ent := range entries {
		info, err := ent.Info()
		if err == nil && info.Mode().IsRegular() && info.ModTime().Before(cutoff) {
			_ = os.Remove(filepath.Join(dir, ent.Name()))
		}
	}
}
