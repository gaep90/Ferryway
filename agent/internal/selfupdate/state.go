// Package selfupdate replaces the agent's own container with one of another image and goes
// back when the new agent does not reach the central (docs/dev/phase3-agent-update-design.md).
//
// A container cannot replace itself, so agent.update prepares everything and starts a
// service container from the agent's current image (the "updater", updater.go), which stops
// the old agent, creates and starts the new one and waits for its proof. The two talk
// through one file in the state volume. Rules that make every cut recoverable:
//
//   - an old agent that starts means going back is all that is left to do: it removes the
//     updater and finishes that itself;
//   - the updater restarts by itself (also with the node) and reads where it was from the
//     file and from the containers; each of its steps can be repeated;
//   - the old container is removed only after the proof, and has no restart policy while it
//     is stopped: after a node restart it never runs next to the new one.
package selfupdate

import (
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"path/filepath"

	"github.com/moby/moby/api/types/container"

	"ferryway/agent/internal/state"
)

const (
	recordFile = "agent-update.json"    // written by the agent that prepares, then by the updater only
	proofFile  = "agent-update-ok.json" // written by the new agent only
)

// Phases of a record.
const (
	phasePrepared = "prepared" // the old agent runs, the updater may start
	phaseReplaced = "replaced" // the new container exists
	phaseBack     = "going_back"
	phaseDone     = "done"   // the new agent stays
	phaseUndone   = "undone" // the old agent is back
)

// Failure codes of a record.
const (
	failNotStarted   = "not_started"
	failNotConnected = "not_connected"
)

type record struct {
	OperationID string `json:"operation_id"`
	Phase       string `json:"phase"`
	Name        string `json:"name"` // of the agent container
	OldID       string `json:"old_id"`
	NewID       string `json:"new_id,omitempty"`
	Image       string `json:"image"`    // reference written in the new container
	ImageID     string `json:"image_id"` // what it must resolve to
	// Restart is the old container's restart policy, put back when it returns.
	Restart container.RestartPolicy `json:"restart"`
	Failure string                  `json:"failure,omitempty"`
}

type proof struct {
	OperationID string `json:"operation_id"`
	ContainerID string `json:"container_id"`
}

func load(dir, name string, into any) (bool, error) {
	b, err := os.ReadFile(filepath.Join(dir, name))
	if errors.Is(err, fs.ErrNotExist) {
		return false, nil
	}
	if err != nil {
		return false, err
	}
	return true, json.Unmarshal(b, into)
}

func save(dir, name string, v any) error {
	b, err := json.Marshal(v)
	if err != nil {
		return err
	}
	return state.WriteFileAtomic(filepath.Join(dir, name), b, 0o600)
}

func loadRecord(dir string) (*record, error) {
	r := &record{}
	ok, err := load(dir, recordFile, r)
	if err != nil || !ok {
		return nil, err
	}
	return r, nil
}
