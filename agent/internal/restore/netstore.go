package restore

import (
	"errors"
	"io/fs"
	"os"
	"path/filepath"

	"ferryway/agent/internal/state"
)

// Networks this agent created (restore.network.create), by Docker network id: one empty file
// per id in the state directory. A network carries no Ferryway label (it is recreated identical
// to the origin's, labels included), so stack.remove without a stack key recognises a leftover
// network of a cancelled migration by this record and removes nothing else.
const netsDir = "created-networks"

func (e *Executor) netFile(id string) (string, bool) {
	if e.StateDir == "" || !objectNamePattern.MatchString(id) {
		return "", false
	}
	return filepath.Join(e.StateDir, netsDir, id), true
}

func (e *Executor) recordNetwork(id string) error {
	f, ok := e.netFile(id)
	if !ok {
		if e.StateDir == "" {
			return nil // unit tests of other operations
		}
		return errors.New("unexpected network id")
	}
	if err := os.MkdirAll(filepath.Dir(f), 0o700); err != nil {
		return err
	}
	return state.WriteFileAtomic(f, nil, idFilePerm)
}

// CreatedNetwork reports whether this agent created the network with that Docker id.
func (e *Executor) CreatedNetwork(id string) bool {
	f, ok := e.netFile(id)
	if !ok {
		return false
	}
	_, err := os.Lstat(f)
	return err == nil
}

// ForgetNetwork drops the record of a network that is gone.
func (e *Executor) ForgetNetwork(id string) {
	if f, ok := e.netFile(id); ok {
		if err := os.Remove(f); err != nil && !errors.Is(err, fs.ErrNotExist) {
			e.log().Warn("network record not removed", "error", err.Error())
		}
	}
}
