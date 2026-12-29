package restore

import (
	"context"
	"errors"
	"maps"
	"slices"
	"strings"
	"time"

	"github.com/moby/moby/api/types/network"

	"ferryway/agent/internal/backup"
	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// Extension adds long operation types to this executor (phase 2: internal/migration, docs/
// dev/phase2-design.md). They share everything a restore operation has: the long-operation
// slot, the executed-id record, the journal entry written before OperationAccepted, the
// result resent in every Resync until BackupResultAck, the numbered logs and the detached
// run context. Only the typed result and its failure code are the extension's own.
type Extension struct {
	// Validate checks the parameters at admission (REJECT_REASON_INVALID).
	Validate func(op *agentv1.Operation) error
	// Timeout is the run's own time limit.
	Timeout func(op *agentv1.Operation) time.Duration
	// Run does the work. The returned result may be partial on an error.
	Run func(ctx context.Context, o *Op, op *agentv1.Operation) (*agentv1.OperationResult, error)
	// Finish writes the typed result's failure code (and, for a failed run, the detail)
	// into res. err is nil on success, context.DeadlineExceeded or context.Canceled when
	// the run's context ended, else the run's error. The outcome is already set.
	Finish func(res *agentv1.OperationResult, err error)
	// Interrupted gives the result of an operation the agent did not finish (restart).
	Interrupted func(res *agentv1.OperationResult)
	// Revise corrects, at the agent's start, a stored result the central does not have yet; true
	// when it changed it. nil: a stored result is final.
	Revise func(res *agentv1.OperationResult) bool
	// Secrets lists the values withheld from every log line of the operation.
	Secrets func(op *agentv1.Operation) []string
	// Acknowledged removes from the journaled result what only the central needed: the entry
	// stays for days after the central has it. nil: nothing to remove.
	Acknowledged func(res *agentv1.OperationResult)
}

// ErrLeftOpen is returned by Extension.Run when the operation outlives this agent process
// (agent.update: the container that sends the result is another one). Nothing is journaled
// or sent; the agent that starts next ends the operation with Extension.Interrupted.
var ErrLeftOpen = errors.New("the next agent ends this operation")

// RestartReleases reports whether a stack is held stopped that an agent restart would start
// again (an in-place hold; a relocate hold stays).
func (e *Executor) RestartReleases() bool {
	for _, en := range e.holdEntries() {
		if h := holdOf(en); h != nil && h.State != holdReleased && h.Purpose != purposeRelocate {
			return true
		}
	}
	return false
}

// Register adds an operation type run by an extension. Call it before the channel opens.
func (e *Executor) Register(opType string, x Extension) {
	e.extMu.Lock()
	defer e.extMu.Unlock()
	if e.ext == nil {
		e.ext = map[string]Extension{}
	}
	e.ext[opType] = x
}

func (e *Executor) extension(opType string) (Extension, bool) {
	e.extMu.Lock()
	defer e.extMu.Unlock()
	x, ok := e.ext[opType]
	return x, ok
}

// Types lists the operation types this executor runs (Hello.operation_types).
func (e *Executor) Types() []string {
	out := slices.Collect(maps.Keys(specs))
	e.extMu.Lock()
	out = append(out, slices.Collect(maps.Keys(e.ext))...)
	e.extMu.Unlock()
	slices.Sort(out)
	return out
}

// Op is the handle of one running extension operation.
type Op struct{ r *run }

// ID is the operation id.
func (o *Op) ID() string { return o.r.id }

// Progress sends a Progress frame (percent -1: unknown) and logs a new step once.
func (o *Op) Progress(step string, percent int32) { o.r.progress(step, percent) }

// Logf adds a numbered log line (names and codes only, never a secret or content).
func (o *Op) Logf(level agentv1.LogLevel, format string, a ...any) { o.r.logf(level, format, a...) }

// Stopping reports that the agent is stopping (a short grace for service containers).
func (o *Op) Stopping() bool { return o.r.e.isStopping() }

// ---------------------------------------------------------------- holds (phase 2)

// HoldInfo describes an active relocate hold.
type HoldInfo struct {
	StackKey   string
	Containers []HoldMember
	// Volumes are the named volumes its containers mount, or mounted when they were stopped.
	Volumes []string
}

// HoldMember is one container of a hold.
type HoldMember struct {
	ID, Name string
}

// RelocateHold returns the hold holdID when it is an active RELOCATE hold of stackKey.
func (e *Executor) RelocateHold(stackKey, holdID string) (HoldInfo, bool) {
	if holdID == "" {
		return HoldInfo{}, false
	}
	en, h := e.loadHold(holdID)
	if en == nil || h.State != holdHeld || h.Purpose != purposeRelocate || en.StackKey != stackKey {
		return HoldInfo{}, false
	}
	info := HoldInfo{StackKey: en.StackKey, Volumes: h.Volumes}
	for _, c := range h.Containers {
		info.Containers = append(info.Containers, HoldMember{ID: c.ID, Name: c.Name})
	}
	return info, true
}

// HoldRecord returns the RELOCATE hold holdID of stackKey whatever its state, with the state
// ("held", "released", ...) and who released it ("pruned" after a stack.remove): a repeated
// stack.remove finds the hold its first run released.
func (e *Executor) HoldRecord(stackKey, holdID string) (info HoldInfo, state, releasedBy string, ok bool) {
	if holdID == "" {
		return HoldInfo{}, "", "", false
	}
	en, h := e.loadHold(holdID)
	if en == nil || h.Purpose != purposeRelocate || en.StackKey != stackKey {
		return HoldInfo{}, "", "", false
	}
	info.StackKey, info.Volumes = en.StackKey, h.Volumes
	for _, c := range h.Containers {
		info.Containers = append(info.Containers, HoldMember{ID: c.ID, Name: c.Name})
	}
	return info, h.State, h.ReleasedBy, true
}

// SavePlan journals what a destructive operation is about to do (stack.remove: the objects,
// before the first removal) in the operation's entry. Without a journal it does nothing.
func (o *Op) SavePlan(plan []byte) error {
	e := o.r.e
	if e.Journal == nil {
		return nil
	}
	e.holdMu.Lock()
	defer e.holdMu.Unlock()
	en, err := e.Journal.Load(o.r.id)
	if err != nil {
		return err
	}
	en.Plan = plan
	return e.Journal.Save(en)
}

// PriorPlans returns the plans journaled by the other operations of a type (stack.remove: what
// an interrupted run was removing), newest first. Without a journal there are none.
func (o *Op) PriorPlans(opType string) [][]byte {
	e := o.r.e
	if e.Journal == nil {
		return nil
	}
	e.holdMu.Lock()
	entries, _, err := e.Journal.List()
	e.holdMu.Unlock()
	if err != nil {
		e.log().Warn("journal not readable", "error", err.Error())
		return nil
	}
	var out [][]byte
	for _, en := range slices.Backward(entries) {
		if en.Kind == opType && en.OperationID != o.r.id && len(en.Plan) > 0 {
			out = append(out, en.Plan)
		}
	}
	return out
}

// PruneHold ends the relocate hold holdID because its stack was removed (stack.remove): the
// hold is released by "pruned", as when its containers are found gone. It reports whether a
// held hold was released.
func (e *Executor) PruneHold(holdID string) bool {
	en, h := e.loadHold(holdID)
	if en == nil || h.State != holdHeld || h.Purpose != purposeRelocate {
		return false
	}
	h.State, h.ReleasedBy, h.ReleasedAt = holdReleased, releasedByPruned, e.now()
	if err := e.saveHold(en, h); err != nil {
		e.log().Warn("hold not written", "operation_id", en.OperationID, "error", err.Error())
		return false
	}
	return true
}

// HoldOf reads the hold of a stack.stop journal entry (tests and the migration package).
func HoldOf(en *backup.Entry) (stackKey, purpose, state string, ok bool) {
	h := holdOf(en)
	if h == nil {
		return "", "", "", false
	}
	return en.StackKey, h.Purpose, h.State, true
}

// ---------------------------------------------------------------- shared helpers

// OwnNetworks returns the agent container's network mode and its other networks, so a
// service container reaches the central wherever the agent does.
func OwnNetworks(own *inventory.Container) (string, map[string]*network.EndpointSettings) {
	return ownNetworks(own)
}

// SocketSource is the host path of the Docker socket mounted into the agent ("" unknown).
func SocketSource(own *inventory.Container) string { return socketSource(own) }

// HostPathRefused applies the stage 10 path rules to a host path the central names (bind
// folders of a migration check, read only): "" when allowed, else "unsupported" (relative,
// not clean, '/', ':' or ',') or "protected" (a protected path, or the Docker socket).
func HostPathRefused(p, dockerRoot, socket string) string {
	if !isAbsClean(p) || p == "/" || strings.ContainsAny(p, ":,\x00") {
		return "unsupported"
	}
	if bindRefused(p, false, dockerRoot, socket) != "" {
		return "protected"
	}
	return ""
}

// DockerRoot returns the Engine's DockerRootDir ("" unknown).
func (e *Executor) DockerRoot(ctx context.Context) string { return e.dockerRoot(ctx) }

// NetworkDifferences names the settings of an existing network that differ from the
// wanted ones (labels excluded), as restore.network.create compares them.
func NetworkDifferences(n network.Inspect, p *agentv1.RestoreNetworkCreateParams) []string {
	return networkDifferences(n, p)
}

// SameVolume reports a volume with the wanted driver and options (labels excluded).
func SameVolume(driver string, opts map[string]string, p *agentv1.RestoreVolumeCreateParams) bool {
	return sameVolume(driver, opts, p)
}

// ResolveHost walks a host path below root (the host's / mounted read-only) without
// following anything outside it (the probe's rule).
func ResolveHost(root, p string) PathInfo { return resolveHost(root, p) }

// ValidRepository checks a repository access as the restore operations do.
func ValidRepository(r *agentv1.RestoreRepository) error { return validRepository(r) }

// HelperRepo builds a service container's repository access from the node identity.
func (e *Executor) HelperRepo(r *agentv1.RestoreRepository) (*HelperRepo, error) {
	return e.helperRepo(r)
}

// Name rules shared with the phase 2 operations.
var (
	SnapshotPattern   = snapshotPattern
	ObjectNamePattern = objectNamePattern
	StackKeyPattern   = stackKeyPattern
)
