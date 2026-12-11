// Package longslot is the node's single slot for long operations: a backup and
// a restore.* operation never run at the same time on one agent (one long
// operation per node, stage 6 design "Locks"; stage 10 integrator note 1). Each
// executor keeps its own admission rules and takes the slot last; the one that
// finds it taken answers BUSY.
package longslot

import "sync"

// Slot holds the id of the running long operation. The zero value is free; a
// nil *Slot never refuses (an executor used on its own, as in unit tests).
type Slot struct {
	mu     sync.Mutex
	holder string
}

// Acquire takes the slot for id; false when another operation holds it.
// Acquiring again with the holder's own id succeeds.
func (s *Slot) Acquire(id string) bool {
	if s == nil {
		return true
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.holder != "" && s.holder != id {
		return false
	}
	s.holder = id
	return true
}

// Release frees the slot when id holds it; other ids are ignored.
func (s *Slot) Release(id string) {
	if s == nil {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.holder == id {
		s.holder = ""
	}
}

// Holder returns the id holding the slot, "" when free.
func (s *Slot) Holder() string {
	if s == nil {
		return ""
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.holder
}
