// Package migration runs the agent side of phase 2, the migration of a stack to another
// node (docs/dev/phase2-design.md, "Agent contract"; rationale and evidence in
// docs/dev/phase2-agent-design.md and spikes/phase2/). Six operation types live here:
//
//   - migration.source.check (old node): sizes, networks, fixed addresses, images, platform;
//   - migration.check (arrival node): ports, networks and parents, images, names, bind
//     folders, free space, as facts (the central decides red, yellow or green, P4);
//   - image.export (old node) and image.import (arrival node): one restic snapshot per image
//     through the repository (P5), two passes on import;
//   - network.address_probe (arrival node): do the fixed IPv4 addresses still answer ARP?
//   - stack.remove (P8): the old stack after the confirmation, the arrival stack after a
//     rollback or a return, or the labelled leftovers of a cancelled migration.
//
// The seventh, migration.copy, is a backup without stop or start (internal/backup).
//
// They run through the restore executor (restore.Extension): one long operation per node,
// the executed-id record, the journal entry before OperationAccepted, the result resent in
// Resync until BackupResultAck (P26), numbered logs. A detail never carries a secret, file
// content, image content, a definition or an Engine error text: Engine errors are reported
// by class.
package migration

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"strings"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/mount"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/restore"
)

// Operation types.
const (
	TypeSourceCheck  = "migration.source.check"
	TypeCheck        = "migration.check"
	TypeImageExport  = "image.export"
	TypeImageImport  = "image.import"
	TypeAddressProbe = "network.address_probe"
	TypeStackRemove  = "stack.remove"
)

// LabelMigration marks the volumes a migration created on the arrival node (P22).
const LabelMigration = "io.ferryway.migration"

// Timeouts (contract table "Types"; P34 for the images).
const (
	defaultSourceCheck = 30 * time.Minute
	maxSourceCheck     = 2 * time.Hour
	defaultCheck       = 10 * time.Minute
	maxCheck           = 30 * time.Minute
	defaultImage       = 60 * time.Minute
	maxImage           = 6 * time.Hour
	defaultProbe       = 2 * time.Minute
	maxProbe           = 10 * time.Minute
	defaultRemove      = 10 * time.Minute
	maxRemove          = 30 * time.Minute
	maxDetailLen       = 200
	maxAddresses       = 64
	maxNames           = 1000
)

// API is the Docker client subset of these operations.
type API interface {
	restore.API
	ImageSave(ctx context.Context, imageIDs []string, saveOpts ...client.ImageSaveOption) (client.ImageSaveResult, error)
	ImageLoad(ctx context.Context, input io.Reader, loadOpts ...client.ImageLoadOption) (client.ImageLoadResult, error)
	ImageRemove(ctx context.Context, imageID string, options client.ImageRemoveOptions) (client.ImageRemoveResult, error)
	VolumeRemove(ctx context.Context, volumeID string, options client.VolumeRemoveOptions) (client.VolumeRemoveResult, error)
	NetworkRemove(ctx context.Context, networkID string, options client.NetworkRemoveOptions) (client.NetworkRemoveResult, error)
}

// Ops runs the phase 2 operations. Register adds them to the restore executor.
type Ops struct {
	R       *restore.Executor
	API     API
	Scanner *inventory.Scanner
	Log     *slog.Logger
	// NodeID is the node id (restic --host of the image snapshots).
	NodeID func() string

	// Service containers. Production leaves these empty: the agent's own image and binary.
	HelperImage  string        // "" = the agent's own image
	HelperCmd    []string      // nil = {restore.AgentBinary, HelperCommand}
	HelperMounts []mount.Mount // extra mounts of every service container
	NamePrefix   string        // "ferryway-svc-"
	StopGrace    time.Duration // SIGINT then SIGKILL after this (15 s)

	// probe replaces the probe service container in unit tests (package-internal).
	probe func(ctx context.Context, s *svcSpec) (*HelperResult, error)
}

type runFunc func(ctx context.Context, o *Ops, op *restore.Op, p *agentv1.Operation) (*agentv1.OperationResult, error)

type typeSpec struct {
	validate func(op *agentv1.Operation) error
	timeout  func(op *agentv1.Operation) time.Duration
	run      runFunc
	empty    func() *agentv1.OperationResult // the typed result with no content
	secrets  func(op *agentv1.Operation) []string
	// acknowledged: see restore.Extension.
	acknowledged func(res *agentv1.OperationResult)
}

var types = map[string]typeSpec{
	TypeSourceCheck: {validate: validateSourceCheck, run: runSourceCheck,
		timeout: func(op *agentv1.Operation) time.Duration {
			return bounded(op.GetMigrationSourceCheck().GetTimeoutS(), defaultSourceCheck, maxSourceCheck)
		},
		empty: func() *agentv1.OperationResult {
			return &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_MigrationSourceCheck{MigrationSourceCheck: &agentv1.MigrationSourceCheckResult{}}}
		},
		// Labels and options may hold a credential: the central keeps them sealed.
		acknowledged: func(res *agentv1.OperationResult) {
			for _, n := range res.GetMigrationSourceCheck().GetNetworks() {
				if s := n.GetSpec(); s != nil {
					s.Labels, s.Options = nil, nil
				}
			}
		}},
	TypeCheck: {validate: validateCheck, run: runCheck,
		timeout: func(op *agentv1.Operation) time.Duration {
			return bounded(op.GetMigrationCheck().GetTimeoutS(), defaultCheck, maxCheck)
		},
		empty: func() *agentv1.OperationResult {
			return &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_MigrationCheck{MigrationCheck: &agentv1.MigrationCheckResult{}}}
		}},
	TypeImageExport: {validate: validateExport, run: runExport,
		timeout: func(op *agentv1.Operation) time.Duration {
			return bounded(op.GetImageExport().GetTimeoutS(), defaultImage, maxImage)
		},
		empty: func() *agentv1.OperationResult {
			return &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_ImageExport{ImageExport: &agentv1.ImageExportResult{}}}
		},
		secrets: func(op *agentv1.Operation) []string {
			return []string{op.GetImageExport().GetRepository().GetPassword()}
		}},
	TypeImageImport: {validate: validateImport, run: runImport,
		timeout: func(op *agentv1.Operation) time.Duration {
			return bounded(op.GetImageImport().GetTimeoutS(), defaultImage, maxImage)
		},
		empty: func() *agentv1.OperationResult {
			return &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_ImageImport{ImageImport: &agentv1.ImageImportResult{}}}
		},
		secrets: func(op *agentv1.Operation) []string {
			return []string{op.GetImageImport().GetRepository().GetPassword()}
		}},
	TypeAddressProbe: {validate: validateProbe, run: runProbe,
		timeout: func(op *agentv1.Operation) time.Duration {
			return bounded(op.GetNetworkAddressProbe().GetTimeoutS(), defaultProbe, maxProbe)
		},
		empty: func() *agentv1.OperationResult {
			return &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_NetworkAddressProbe{NetworkAddressProbe: &agentv1.NetworkAddressProbeResult{}}}
		}},
	TypeStackRemove: {validate: validateRemove, run: runRemove,
		timeout: func(op *agentv1.Operation) time.Duration {
			return bounded(op.GetStackRemove().GetTimeoutS(), defaultRemove, maxRemove)
		},
		empty: func() *agentv1.OperationResult {
			return &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_StackRemove{StackRemove: &agentv1.StackRemoveResult{}}}
		}},
}

// Types lists the operation types of this package.
func Types() []string {
	return []string{TypeSourceCheck, TypeCheck, TypeImageExport, TypeImageImport, TypeAddressProbe, TypeStackRemove}
}

// Register adds the operation types to the restore executor. Call it before the executor's
// recovery (RecoverAll), so an interrupted phase 2 operation gets its typed result.
func (o *Ops) Register() {
	for name, t := range types {
		t := t
		o.R.Register(name, restore.Extension{
			Validate: t.validate,
			Timeout:  t.timeout,
			Run: func(ctx context.Context, op *restore.Op, p *agentv1.Operation) (*agentv1.OperationResult, error) {
				res, err := t.run(ctx, o, op, p)
				if res == nil || res.GetTypedResult() == nil {
					res = t.empty()
				}
				return res, err
			},
			Finish: func(res *agentv1.OperationResult, err error) {
				if res.GetTypedResult() == nil {
					res.TypedResult = t.empty().GetTypedResult()
				}
				finish(res, err)
			},
			Interrupted: func(res *agentv1.OperationResult) {
				res.TypedResult = t.empty().GetTypedResult()
				setFailure(res, agentv1.MigrationFailure_MIGRATION_FAILURE_CANCELLED, false)
			},
			Secrets: func(op *agentv1.Operation) []string {
				if t.secrets == nil {
					return nil
				}
				return t.secrets(op)
			},
			Acknowledged: t.acknowledged,
		})
	}
}

func (o *Ops) log() *slog.Logger {
	if o.Log != nil {
		return o.Log
	}
	return slog.New(slog.DiscardHandler)
}

// bounded returns s seconds within (0, max], or def when s is 0.
func bounded(s uint32, def, max time.Duration) time.Duration {
	if s == 0 {
		return def
	}
	return min(time.Duration(s)*time.Second, max)
}

// ---------------------------------------------------------------- failures

// failErr is a typed failure: the code goes into the typed result, the text into detail.
type failErr struct {
	code   agentv1.MigrationFailure
	detail string
}

func (f *failErr) Error() string { return f.detail }

// fail builds a failErr whose detail is "<code>" or "<code>: <what>". what holds object
// names or codes only.
func fail(code agentv1.MigrationFailure, what string) error {
	d := failureCode(code)
	if what != "" {
		d += ": " + what
	}
	return &failErr{code: code, detail: d}
}

func failureCode(code agentv1.MigrationFailure) string {
	return strings.ToLower(strings.TrimPrefix(code.String(), "MIGRATION_FAILURE_"))
}

// dockerFail is an Engine error by class only (never the Engine's text).
func dockerFail(what string, err error) error {
	return fail(agentv1.MigrationFailure_MIGRATION_FAILURE_DOCKER, what+": "+errClass(err))
}

func errClass(err error) string {
	switch {
	case err == nil:
		return "none"
	case cerrdefs.IsNotFound(err):
		return "not_found"
	case cerrdefs.IsConflict(err), cerrdefs.IsAlreadyExists(err):
		return "conflict"
	case cerrdefs.IsInvalidArgument(err):
		return "invalid"
	case cerrdefs.IsPermissionDenied(err), cerrdefs.IsUnauthorized(err):
		return "denied"
	case cerrdefs.IsUnavailable(err):
		return "unavailable"
	case errors.Is(err, context.DeadlineExceeded):
		return "timeout"
	case errors.Is(err, context.Canceled):
		return "cancelled"
	}
	return "error"
}

// finish writes the failure code and, for a failed run, the detail.
func finish(res *agentv1.OperationResult, err error) {
	var fe *failErr
	switch {
	case err == nil:
		// A per-item failure (an image) may have set the code already.
		setFailure(res, agentv1.MigrationFailure_MIGRATION_FAILURE_NONE, true)
	case errors.Is(err, context.DeadlineExceeded):
		setFailure(res, agentv1.MigrationFailure_MIGRATION_FAILURE_TIMED_OUT, false)
	case errors.Is(err, context.Canceled):
		setFailure(res, agentv1.MigrationFailure_MIGRATION_FAILURE_CANCELLED, false)
	case errors.As(err, &fe):
		res.Detail = fe.detail
		setFailure(res, fe.code, false)
	default:
		res.Detail = "docker: " + errClass(err)
		setFailure(res, agentv1.MigrationFailure_MIGRATION_FAILURE_DOCKER, false)
	}
	if len(res.Detail) > maxDetailLen {
		res.Detail = res.Detail[:maxDetailLen] + "..."
	}
}

// setFailure writes the failure into the typed result (onlyUnset: keep a code already set).
func setFailure(res *agentv1.OperationResult, code agentv1.MigrationFailure, onlyUnset bool) {
	set := func(f *agentv1.MigrationFailure) {
		if !onlyUnset || *f == agentv1.MigrationFailure_MIGRATION_FAILURE_UNSPECIFIED {
			*f = code
		}
	}
	switch t := res.GetTypedResult().(type) {
	case *agentv1.OperationResult_MigrationSourceCheck:
		set(&t.MigrationSourceCheck.Failure)
	case *agentv1.OperationResult_MigrationCheck:
		set(&t.MigrationCheck.Failure)
	case *agentv1.OperationResult_ImageExport:
		set(&t.ImageExport.Failure)
	case *agentv1.OperationResult_ImageImport:
		set(&t.ImageImport.Failure)
	case *agentv1.OperationResult_NetworkAddressProbe:
		set(&t.NetworkAddressProbe.Failure)
	case *agentv1.OperationResult_StackRemove:
		set(&t.StackRemove.Failure)
	}
}

// invalid builds a validation error (REJECT_REASON_INVALID).
func invalid(text string) error { return errors.New(text) }

// stackFor finds the stack of a key in a scan.
func stackFor(scan *inventory.Scan, key string) *inventory.Stack {
	for _, st := range scan.Stacks {
		if st.Key == key {
			return st
		}
	}
	return nil
}

// boundCtx gives an Engine call a bounded context.
func boundCtx(ctx context.Context, d time.Duration) (context.Context, context.CancelFunc) {
	return context.WithTimeout(ctx, d)
}
