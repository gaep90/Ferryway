package backup

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"time"

	"google.golang.org/protobuf/encoding/protojson"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/state"
)

// Journal states, in the order the executor writes them.
const (
	StatePreparing = "preparing" // accepted, stack untouched
	StateStopping  = "stopping"
	StateCopying   = "copying"
	StateStarting  = "starting"
	StateHealth    = "health"
	StateFinished  = "finished"
)

// JournalFormat is the version of the entry layout.
const JournalFormat = 1

// Journal retention (design): entries are kept until reported and at least 7
// days, then pruned; at most 500 files.
const (
	JournalKeep    = 7 * 24 * time.Hour
	JournalMaxKeep = 500
)

// JContainer is one container of the stack in the journal.
type JContainer struct {
	ID             string `json:"id"`
	Name           string `json:"name"`
	WasRunning     bool   `json:"was_running"`
	StoppedByAgent bool   `json:"stopped_by_agent"` // written before the stop request
	StartedByAgent bool   `json:"started_by_agent"`
	RestartPolicy  string `json:"restart_policy"`
	StopFailed     bool   `json:"stop_failed,omitempty"` // the stop request returned an error
	Order          int    `json:"order"`                 // position in the start order, -1 when not running before
	Waits          []Wait `json:"waits,omitempty"`
}

// Entry is the journal file of one operation. It never holds a secret: no
// password, no repository URL, no definition text.
type Entry struct {
	Format           int          `json:"format"`
	OperationID      string       `json:"operation_id"`
	Kind             string       `json:"kind"`
	StackKey         string       `json:"stack_key"`
	State            string       `json:"state"`
	Outcome          string       `json:"outcome"` // "" while running, then the OperationOutcome name
	Failure          string       `json:"failure"` // BackupFailure name
	Detail           string       `json:"detail"`
	Containers       []JContainer `json:"containers"`
	ServiceContainer string       `json:"service_container"`
	HealthTimeoutS   uint32       `json:"health_timeout_s"`
	DowntimeDeadline time.Time    `json:"downtime_deadline"`
	StoppedAt        time.Time    `json:"stopped_at"`
	StartedAt        time.Time    `json:"started_at"`
	HealthyAt        time.Time    `json:"healthy_at"`
	// UpAt is when every container was up, the start of the stability window
	// that HealthyAt confirmed: the downtime ends there.
	UpAt time.Time `json:"up_at"`
	// Copy is written when restic ends, before the restart: a snapshot made
	// before an agent restart is still reported.
	Copy  *CopyRecord  `json:"copy,omitempty"`
	Steps []StepRecord `json:"steps,omitempty"`
	// Hot is the first pass, stack running; FullCheck is why the second one reads every
	// file ("" = only the touched ones).
	Hot       *CopyRecord `json:"hot,omitempty"`
	FullCheck string      `json:"full_check,omitempty"`
	// Result is the OperationResult in protobuf JSON, written before it is sent.
	Result    json.RawMessage `json:"result,omitempty"`
	LogSeq    uint64          `json:"log_seq"`
	Seq       uint64          `json:"seq"`
	CreatedAt time.Time       `json:"created_at"`
	UpdatedAt time.Time       `json:"updated_at"`
	Reported  bool            `json:"reported"`
	// Mode, HoldID and MigrationID describe a migration.copy (phase 2): "hot" or "final", the
	// RELOCATE hold a final copy runs under, and the migration of the fw-migration tag.
	Mode        string `json:"mode,omitempty"`
	HoldID      string `json:"hold_id,omitempty"`
	MigrationID string `json:"migration_id,omitempty"`
	// Plan lists what a destructive phase 2 operation removes (stack.remove), journaled
	// before the first removal.
	Plan json.RawMessage `json:"plan,omitempty"`
	// Hold is the stack hold of a stack.stop entry (stage 10, restore package): the
	// entry outlives its operation while the hold is active (State is not "finished").
	Hold json.RawMessage `json:"hold,omitempty"`

	lastHealth map[string]ContainerStatus // last health read, for the result; not journaled
}

// IsBackup reports whether the entry is a backup's: the journal directory is shared with
// the stage 10 restore and stack operations, which have their own kinds and recovery.
// A migration.copy (phase 2) is a backup without stop or start: same executor, same entry.
func (e *Entry) IsBackup() bool {
	return e.Kind == "" || e.Kind == TypeBackup || e.Kind == TypeMigrationCopy
}

// Finished reports whether the operation reached its outcome.
func (e *Entry) Finished() bool { return e.State == StateFinished }

// SetResult stores r in the entry.
func (e *Entry) SetResult(r *agentv1.OperationResult) error {
	b, err := protojson.Marshal(r)
	if err != nil {
		return err
	}
	e.Result = b
	return nil
}

// LoadResult returns the stored OperationResult, nil when none.
func (e *Entry) LoadResult() (*agentv1.OperationResult, error) {
	if len(e.Result) == 0 {
		return nil, nil
	}
	r := &agentv1.OperationResult{}
	if err := protojson.Unmarshal(e.Result, r); err != nil {
		return nil, err
	}
	return r, nil
}

// StepRecord is one step transition.
type StepRecord struct {
	Step   string `json:"step"`
	State  string `json:"state"`
	At     int64  `json:"at_unix_ms"`
	Detail string `json:"detail,omitempty"`
}

// CopyRecord is the outcome of the restic run.
type CopyRecord struct {
	SnapshotID        string   `json:"snapshot_id"`
	Summary           *Summary `json:"summary,omitempty"`
	ExitCode          int      `json:"restic_exit_code"`
	Complete          bool     `json:"complete"`
	Unreadable        []string `json:"unreadable,omitempty"`
	UnreadableCount   uint32   `json:"unreadable_count"`
	StaleLockPossible bool     `json:"stale_lock_possible"`
}

// LogRecord is one line of <id>.log.
type LogRecord struct {
	Seq   uint64 `json:"seq"`
	At    int64  `json:"at_unix_ms"`
	Level int32  `json:"level"`
	Text  string `json:"text"`
}

// Journal is the directory /state/journal.
type Journal struct {
	dir string
	now func() time.Time
}

var journalID = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$`)

// ErrExists is returned by Create for an id already in the journal.
var ErrExists = errors.New("operation id already in the journal")

// ValidID reports whether id can name a journal file.
func ValidID(id string) bool { return journalID.MatchString(id) }

// OpenJournal creates dir (0700) and removes temporary files left by a crash
// in the middle of an atomic write (B5).
func OpenJournal(dir string, now func() time.Time) (*Journal, error) {
	if now == nil {
		now = time.Now
	}
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, fmt.Errorf("journal dir: %w", err)
	}
	j := &Journal{dir: dir, now: now}
	ents, err := os.ReadDir(dir)
	if err != nil {
		return nil, fmt.Errorf("journal dir: %w", err)
	}
	for _, de := range ents {
		if strings.HasPrefix(de.Name(), ".") && strings.Contains(de.Name(), ".tmp-") {
			_ = os.Remove(filepath.Join(dir, de.Name()))
		}
	}
	return j, nil
}

func (j *Journal) path(id string) string    { return filepath.Join(j.dir, id+".json") }
func (j *Journal) logPath(id string) string { return filepath.Join(j.dir, id+".log") }

// Dir is the journal's directory.
func (j *Journal) Dir() string { return j.dir }

// Has reports whether an entry exists for id.
func (j *Journal) Has(id string) bool {
	if !ValidID(id) {
		return false
	}
	_, err := os.Stat(j.path(id))
	return err == nil
}

// Create writes a new entry; ErrExists if the id is already there.
func (j *Journal) Create(e *Entry) error {
	if !ValidID(e.OperationID) {
		return errors.New("invalid operation id for the journal")
	}
	if j.Has(e.OperationID) {
		return ErrExists
	}
	e.Format = JournalFormat
	if e.CreatedAt.IsZero() {
		e.CreatedAt = j.now()
	}
	return j.Save(e)
}

// Save writes the entry atomically (temp file, fsync, rename, directory fsync).
func (j *Journal) Save(e *Entry) error {
	e.Seq++
	e.UpdatedAt = j.now()
	b, err := json.Marshal(e)
	if err != nil {
		return err
	}
	return state.WriteFileAtomic(j.path(e.OperationID), b, 0o600)
}

// Load reads one entry.
func (j *Journal) Load(id string) (*Entry, error) {
	if !ValidID(id) {
		return nil, fs.ErrNotExist
	}
	b, err := os.ReadFile(j.path(id))
	if err != nil {
		return nil, err
	}
	e := &Entry{}
	if err := json.Unmarshal(b, e); err != nil {
		return nil, fmt.Errorf("journal entry %s: %w", id, err)
	}
	return e, nil
}

// List returns every readable entry, oldest first. Unreadable files are
// returned by name in bad (they are kept for a human to look at).
func (j *Journal) List() (entries []*Entry, bad []string, err error) {
	des, err := os.ReadDir(j.dir)
	if err != nil {
		return nil, nil, err
	}
	for _, de := range des {
		n := de.Name()
		if !strings.HasSuffix(n, ".json") || strings.HasPrefix(n, ".") {
			continue
		}
		e, err := j.Load(strings.TrimSuffix(n, ".json"))
		if err != nil {
			bad = append(bad, n)
			continue
		}
		entries = append(entries, e)
	}
	slices.SortFunc(entries, func(a, b *Entry) int { return a.CreatedAt.Compare(b.CreatedAt) })
	return entries, bad, nil
}

// Prune removes reported entries older than JournalKeep, and the oldest
// reported ones beyond JournalMaxKeep files. Unreported entries are never removed.
func (j *Journal) Prune() error {
	entries, _, err := j.List()
	if err != nil {
		return err
	}
	now := j.now()
	n := len(entries)
	for _, e := range entries {
		if !e.Reported || !e.Finished() {
			continue
		}
		if now.Sub(e.UpdatedAt) > JournalKeep || n > JournalMaxKeep {
			_ = os.Remove(j.path(e.OperationID))
			_ = os.Remove(j.logPath(e.OperationID))
			n--
		}
	}
	return nil
}

// AppendLogs appends records to <id>.log and syncs the file.
func (j *Journal) AppendLogs(id string, recs []LogRecord) error {
	if !ValidID(id) {
		return errors.New("invalid operation id for the journal")
	}
	if len(recs) == 0 {
		return nil
	}
	var buf bytes.Buffer
	for _, r := range recs {
		b, err := json.Marshal(r)
		if err != nil {
			return err
		}
		buf.Write(b)
		buf.WriteByte('\n')
	}
	f, err := os.OpenFile(j.logPath(id), os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		return err
	}
	if _, err := f.Write(buf.Bytes()); err != nil {
		_ = f.Close()
		return err
	}
	if err := f.Sync(); err != nil {
		_ = f.Close()
		return err
	}
	return f.Close()
}

// ReadLogs returns the records of <id>.log; a torn last line (crash during an
// append) is skipped.
func (j *Journal) ReadLogs(id string) ([]LogRecord, error) {
	if !ValidID(id) {
		return nil, fs.ErrNotExist
	}
	f, err := os.Open(j.logPath(id))
	if errors.Is(err, fs.ErrNotExist) {
		return nil, nil
	}
	if err != nil {
		return nil, err
	}
	defer f.Close()
	var out []LogRecord
	sc := bufio.NewScanner(f)
	sc.Buffer(make([]byte, 64<<10), 1<<20)
	for sc.Scan() {
		var r LogRecord
		if json.Unmarshal(sc.Bytes(), &r) == nil && r.Seq > 0 {
			out = append(out, r)
		}
	}
	return out, sc.Err()
}
