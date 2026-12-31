package backup

import (
	"bufio"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"slices"
	"strconv"
	"strings"
	"time"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// A backup reads the data twice. The first pass runs with the stack up: it reads every
// file, sends the new blocks and measures the speed. The second one is the backup: the
// stack is stopped and nearly everything is already in the repository.
//
// The first snapshot is never a backup (tag fw-kind=hot) and never the second pass's
// parent: a page written through a memory map while it is still dirty does not move the
// file's times, so restic would skip a file that changed after the first pass read it
// (proved with 0.20.0). The parent is the last real copy, or none and every file is read.

// Reasons for reading every file again while the stack is stopped.
const (
	fullFirstCopy    = "first_copy"
	fullOption       = "option"
	fullHiddenChange = "hidden_change"
	fullCheckFailed  = "check_failed"
)

// fullCheckOf is why the copy the parameters ask for reads every file, "" when it has a parent.
func fullCheckOf(p *agentv1.BackupParams) string {
	switch {
	case p.GetFullCheck():
		return fullOption
	case p.GetParentSnapshotId() == "":
		return fullFirstCopy
	}
	return ""
}

// maxCompared bounds the files compared one by one between the two snapshots; above it
// the second pass reads everything.
const maxCompared = 1_000_000

var errTooMany = errors.New("too many changed files to compare")

// hotPass is the first pass, stack running. A failure ends the operation before the stop.
func (e *Executor) hotPass(r *run) (agentv1.BackupFailure, string) {
	e.step(r, StepHot, StepRunning, "")
	timer := time.AfterFunc(r.settings.HotLimit, func() { r.abort(errHotLimit) })
	defer timer.Stop()
	args := append(e.backupArgs(r, "hot"), "--force", DataRoot)
	p, f, detail := e.runBackup(r, "-hot", StepHot, args)
	if f == 0 && p.rec.SnapshotID == "" {
		if p.interrupted {
			f, detail = abortFailure(context.Cause(r.ctx))
		} else {
			f, detail = agentv1.BackupFailure_BACKUP_FAILURE_HOT_PASS, copyFailedDetail("hot_failed", p)
		}
	}
	if p != nil {
		r.probeKilled = r.probeKilled || p.rec.StaleLockPossible
	}
	if f != 0 {
		e.step(r, StepHot, StepFailed, detail)
		return f, detail
	}
	// Files that vanish or are locked while the stack runs say nothing about the backup.
	p.rec.Unreadable, p.rec.UnreadableCount = nil, 0
	r.entry.Hot = p.rec
	e.logf(r, agentv1.LogLevel_LOG_LEVEL_INFO, "first pass done with the stack running: snapshot %s", p.rec.SnapshotID[:min(12, len(p.rec.SnapshotID))])
	if r.entry.FullCheck == "" {
		found := e.compareWithParent(r, p.rec.SnapshotID)
		if c := cause(r); c != nil {
			f, detail = abortFailure(c)
			e.step(r, StepHot, StepFailed, detail)
			return f, detail
		}
		r.entry.FullCheck = found
	}
	e.step(r, StepHot, StepDone, "")
	return 0, ""
}

// compareWithParent is why every file must be read again after the stop, from what the pass with
// the stack running (snapshot hot) read; "" when the parent can be trusted.
func (e *Executor) compareWithParent(r *run, hot string) string {
	hidden, err := e.hiddenChange(r, r.p.GetParentSnapshotId(), hot)
	switch {
	case err != nil:
		e.logf(r, agentv1.LogLevel_LOG_LEVEL_WARN, "comparison with the last copy failed (%s): every file is read again after the stop", short(err))
		return fullCheckFailed
	case hidden:
		e.logf(r, agentv1.LogLevel_LOG_LEVEL_WARN, "a file changed without a new date, size or inode: every file is read again after the stop")
		return fullHiddenChange
	}
	return ""
}

type digest [16]byte

func digestOf(parts ...string) digest {
	h := sha256.Sum256([]byte(strings.Join(parts, "\x00")))
	return digest(h[:16])
}

// hiddenChange reports whether a file has other content in the hot snapshot than in the
// last real copy with the attributes restic compares (mtime, ctime, size, inode) all
// equal: the second pass would skip it.
func (e *Executor) hiddenChange(r *run, parent, hot string) (bool, error) {
	modified := map[digest]*digest{}
	err := e.query(r, "-diff", []string{"diff", "--json", parent, hot}, func(line []byte) error {
		var c struct {
			Type     string `json:"message_type"`
			Path     string `json:"path"`
			Modifier string `json:"modifier"`
		}
		if err := json.Unmarshal(line, &c); err != nil {
			return errors.New("restic diff output unreadable")
		}
		if c.Type == "change" && strings.Contains(c.Modifier, "M") {
			if len(modified) >= maxCompared {
				return errTooMany
			}
			modified[digestOf(c.Path)] = nil
		}
		return nil
	})
	if err != nil || len(modified) == 0 {
		return false, err
	}
	list := func(suffix, snapshot string, each func(path, attrs digest)) error {
		return e.query(r, suffix, []string{"ls", "--json", snapshot}, func(line []byte) error {
			var n struct {
				Type  string      `json:"type"`
				Path  string      `json:"path"`
				Size  json.Number `json:"size"`
				Inode json.Number `json:"inode"`
				Mtime string      `json:"mtime"`
				Ctime string      `json:"ctime"`
			}
			if err := json.Unmarshal(line, &n); err != nil {
				return errors.New("restic ls output unreadable")
			}
			if n.Type == "file" {
				each(digestOf(n.Path), digestOf(n.Mtime, n.Ctime, n.Size.String(), n.Inode.String()))
			}
			return nil
		})
	}
	if err := list("-ls1", parent, func(path, attrs digest) {
		if _, ok := modified[path]; ok {
			modified[path] = &attrs
		}
	}); err != nil {
		return false, err
	}
	seen, hidden := 0, false
	if err := list("-ls2", hot, func(path, attrs digest) {
		if old := modified[path]; old != nil {
			seen++
			hidden = hidden || *old == attrs
		}
	}); err != nil {
		return false, err
	}
	if !hidden && seen < len(modified) {
		return false, fmt.Errorf("%d changed files not listed", len(modified)-seen)
	}
	return hidden, nil
}

// query runs a read-only restic command in a service container and gives each line of
// its output to line.
func (e *Executor) query(r *run, suffix string, args []string, line func([]byte) error) error {
	svc, err := e.startService(r, suffix, args, nil)
	if err != nil {
		return err
	}
	defer e.removeService(svc.ID())
	var lineErr error
	outDone := make(chan struct{})
	go func() {
		defer close(outDone)
		sc := bufio.NewScanner(svc.Stdout())
		sc.Buffer(make([]byte, 64<<10), 1<<20)
		for lineErr == nil && sc.Scan() {
			if b := sc.Bytes(); len(b) > 0 {
				lineErr = line(b)
			}
		}
		if lineErr == nil {
			lineErr = sc.Err()
		}
		_, _ = io.Copy(io.Discard, svc.Stdout())
	}()
	errDone := make(chan struct{})
	go func() {
		defer close(errDone)
		e.readStderr(r, svc.Stderr(), false)
	}()
	code := -1
	select {
	case code = <-svc.Done():
	case <-r.ctx.Done():
		var killed bool
		code, killed = e.stopService(svc)
		r.probeKilled = r.probeKilled || killed
	}
	<-outDone
	<-errDone
	if c := cause(r); c != nil {
		return c
	}
	if code != ExitOK {
		return fmt.Errorf("restic %s exit %d", args[0], code)
	}
	return lineErr
}

// backupArgs are the arguments both passes share. kind is "data" for the backup: the
// central, the retention and the restore only know those snapshots as copies.
func (e *Executor) backupArgs(r *run, kind string) []string {
	node := e.NodeID()
	tags := []string{"fw-stack=" + r.p.GetStackId(), "fw-op=" + r.id, "fw-kind=" + kind, "fw-node=" + node}
	if r.mig != nil {
		tags = append(tags, r.mig.extraTags()...)
	}
	args := []string{"backup", "--json", "--host", node, "--tag", strings.Join(tags, ",")}
	if n := r.p.GetLimitUploadKib(); n > 0 {
		args = append(args, "--limit-upload", strconv.FormatUint(uint64(n), 10))
	}
	return args
}

// pass is how one restic backup ended.
type pass struct {
	rec                 *CopyRecord
	killed, interrupted bool
	lastErr             string
}

func copyFailedDetail(code string, p *pass) string {
	d := fmt.Sprintf("%s: restic exit %d", code, p.rec.ExitCode)
	if p.lastErr != "" {
		d += ": " + p.lastErr
	}
	return clip(d, maxDetail)
}

// runBackup runs one "restic backup" in a service container and waits for its end. The
// record has a snapshot id only when restic wrote a snapshot. A failure is returned only
// when the container did not start (p is then nil).
func (e *Executor) runBackup(r *run, suffix, step string, args []string) (p *pass, f agentv1.BackupFailure, detail string) {
	r.mu.Lock()
	r.lastProgress, r.retryingSince, r.lastRetryAt, r.lastRetryLog = time.Time{}, time.Time{}, time.Time{}, time.Time{}
	r.progressStep, r.progressMark = step, [2]uint64{}
	r.unreadable, r.unreadableN, r.lastExitErr, r.summary = nil, 0, "", nil
	r.mu.Unlock()
	svc, err := e.startService(r, suffix, args, r.plan.Mounts)
	if errors.Is(err, errJournal) {
		return nil, agentv1.BackupFailure_BACKUP_FAILURE_JOURNAL, "journal_write_failed"
	}
	if err != nil {
		e.logf(r, agentv1.LogLevel_LOG_LEVEL_ERROR, "service container not started: %s", short(err))
		return nil, agentv1.BackupFailure_BACKUP_FAILURE_SERVICE_CONTAINER, "service_container"
	}
	defer e.removeService(svc.ID())
	outDone := make(chan struct{})
	go func() {
		defer close(outDone)
		e.readStdout(r, svc.Stdout())
	}()
	errDone := make(chan struct{})
	go func() {
		defer close(errDone)
		e.readStderr(r, svc.Stderr(), true)
	}()
	code := -1
	p = &pass{}
wait:
	for {
		select {
		case code = <-svc.Done():
			break wait
		case <-r.ctx.Done():
			e.logf(r, agentv1.LogLevel_LOG_LEVEL_WARN, "stopping restic: %s", short(context.Cause(r.ctx)))
			code, p.killed = e.stopService(svc)
			p.interrupted = true
			break wait
		case <-e.Clock.After(e.Timing.Poll):
			now := e.Clock.Now()
			r.mu.Lock()
			// No "retrying" line for a whole grace: the repository answers again,
			// even when no counter moves (restic repeats the same status line
			// while it uploads or retries; measured with 0.20.0).
			if !r.retryingSince.IsZero() && now.Sub(r.lastRetryAt) >= r.settings.UnreachableGrace {
				r.retryingSince = time.Time{}
			}
			since := r.retryingSince
			r.mu.Unlock()
			if !since.IsZero() && now.Sub(since) >= r.settings.UnreachableGrace {
				e.logf(r, agentv1.LogLevel_LOG_LEVEL_ERROR, "the repository has been unreachable for %s", r.settings.UnreachableGrace)
				r.abort(errUnreachable)
			}
		}
	}
	<-outDone
	<-errDone
	p.rec = &CopyRecord{ExitCode: code, StaleLockPossible: p.killed || code == ExitKilled}
	r.mu.Lock()
	p.rec.Unreadable, p.rec.UnreadableCount = slices.Clone(r.unreadable), r.unreadableN
	sum := r.summary
	p.lastErr = r.lastExitErr
	r.mu.Unlock()
	if ok, complete := CopyOutcome(code); ok && sum != nil && sum.SnapshotID != "" {
		p.rec.SnapshotID, p.rec.Summary, p.rec.Complete = sum.SnapshotID, sum, complete
	}
	if p.killed {
		e.logf(r, agentv1.LogLevel_LOG_LEVEL_WARN, "restic did not stop within %s and was killed: a repository lock may be left", e.Timing.StopGrace)
	}
	return p, 0, ""
}
