package restore

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io/fs"
	"os"
	"path/filepath"
	"sync"
	"time"

	"ferryway/agent/internal/state"
)

// policyDir is the folder of the policy journal inside the agent's state directory.
const (
	policyDir      = "restore-policies"
	policyKeptFor  = 30 * 24 * time.Hour // an older record is ignored (a forgotten migration)
	policyFilePerm = 0o600
)

// policyRecord holds the restart policies of one stack as they were before SET_NO
// changed them, by container ID (a recreated container is a new one).
type policyRecord struct {
	Stack      string                    `json:"stack"`
	At         time.Time                 `json:"at"`
	Containers map[string]recordedPolicy `json:"containers"`
}

type recordedPolicy struct {
	Name       string `json:"name"`
	Policy     string `json:"policy"`
	MaxRetries uint32 `json:"max_retries"`
}

// policyStore keeps the records in files of the state directory, or in memory when the
// executor has none (unit tests of other operations).
type policyStore struct {
	dir string
	mu  sync.Mutex
	mem map[string]*policyRecord
}

func (s *policyStore) file(stack string) string {
	h := sha256.Sum256([]byte(stack))
	return filepath.Join(s.dir, policyDir, hex.EncodeToString(h[:16])+".json")
}

// load returns the record of a stack, nil when there is none or it is too old.
func (s *policyStore) load(stack string, now time.Time) (*policyRecord, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var rec *policyRecord
	if s.dir == "" {
		rec = s.mem[stack]
	} else {
		b, err := os.ReadFile(s.file(stack))
		if errors.Is(err, fs.ErrNotExist) {
			return nil, nil
		}
		if err != nil {
			return nil, err
		}
		rec = &policyRecord{}
		if err := json.Unmarshal(b, rec); err != nil {
			return nil, nil // unreadable: as if absent (the live policies are used)
		}
	}
	if rec == nil || rec.Stack != stack || now.Sub(rec.At) > policyKeptFor {
		return nil, nil
	}
	return rec, nil
}

// save writes the record before any policy is changed (atomic replace).
func (s *policyStore) save(rec *policyRecord) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.dir == "" {
		if s.mem == nil {
			s.mem = map[string]*policyRecord{}
		}
		s.mem[rec.Stack] = rec
		return nil
	}
	if err := os.MkdirAll(filepath.Join(s.dir, policyDir), 0o700); err != nil {
		return err
	}
	b, err := json.Marshal(rec)
	if err != nil {
		return err
	}
	return state.WriteFileAtomic(s.file(rec.Stack), b, policyFilePerm)
}

// drop removes the record of a stack (after a RESTORE).
func (s *policyStore) drop(stack string) error {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.dir == "" {
		delete(s.mem, stack)
		return nil
	}
	if err := os.Remove(s.file(stack)); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	return nil
}
