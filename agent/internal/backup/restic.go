package backup

import (
	"encoding/json"
	"strings"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// restic JSON output (restic 0.20.0, https://restic.readthedocs.io/en/stable/075_scripting.html;
// checked in spikes/stage6 B3). Keys are omitted when zero or empty, so every
// field defaults to its zero value.

// Status is a "status" line of "restic backup --json" (stdout).
type Status struct {
	PercentDone      float64 `json:"percent_done"`
	TotalFiles       uint64  `json:"total_files"`
	FilesDone        uint64  `json:"files_done"`
	TotalBytes       int64   `json:"total_bytes"`
	BytesDone        int64   `json:"bytes_done"` // data read, not uploaded (B3)
	SecondsRemaining int64   `json:"seconds_remaining"`
}

// Summary is the "summary" line of "restic backup --json" (stdout).
type Summary struct {
	FilesNew            uint64  `json:"files_new"`
	FilesChanged        uint64  `json:"files_changed"`
	FilesUnmodified     uint64  `json:"files_unmodified"`
	TotalFilesProcessed uint64  `json:"total_files_processed"`
	TotalBytesProcessed uint64  `json:"total_bytes_processed"`
	DataAdded           uint64  `json:"data_added"`
	DataAddedPacked     uint64  `json:"data_added_packed"`
	TotalDuration       float64 `json:"total_duration"`
	BackupStart         string  `json:"backup_start"`
	BackupEnd           string  `json:"backup_end"`
	SnapshotID          string  `json:"snapshot_id"`
}

// Proto converts the summary.
func (s *Summary) Proto() *agentv1.BackupResticSummary {
	if s == nil {
		return nil
	}
	return &agentv1.BackupResticSummary{
		FilesNew: s.FilesNew, FilesChanged: s.FilesChanged, FilesUnmodified: s.FilesUnmodified,
		TotalFilesProcessed: s.TotalFilesProcessed, TotalBytesProcessed: s.TotalBytesProcessed,
		DataAdded: s.DataAdded, DataAddedPacked: s.DataAddedPacked, TotalDurationS: s.TotalDuration,
		BackupStart: s.BackupStart, BackupEnd: s.BackupEnd,
	}
}

// LineKind classifies one output line.
type LineKind int

// Line kinds.
const (
	LineOther     LineKind = iota // plain text, unknown JSON
	LineStatus                    // stdout status
	LineSummary                   // stdout summary
	LineError                     // stderr JSON error (unreadable file and others)
	LineExitError                 // stderr JSON exit_error
	LineRetrying                  // stderr plain text "... retrying after ..." (repository unreachable, B3 §12)
)

// Line is one parsed output line.
type Line struct {
	Kind    LineKind
	Status  Status
	Summary Summary
	// Error and exit_error.
	Message string
	During  string // scan | archival | ...
	Item    string // path inside the service container
	Code    int
	Text    string // the raw line, for LineOther and LineRetrying
}

// ParseLine parses one line of restic output.
func ParseLine(b []byte) Line {
	s := strings.TrimSpace(string(b))
	if !strings.HasPrefix(s, "{") {
		if strings.Contains(s, "retrying after") || strings.Contains(s, ", retrying") {
			return Line{Kind: LineRetrying, Text: s}
		}
		return Line{Kind: LineOther, Text: s}
	}
	var head struct {
		MessageType string `json:"message_type"`
	}
	if json.Unmarshal([]byte(s), &head) != nil {
		return Line{Kind: LineOther, Text: s}
	}
	switch head.MessageType {
	case "status":
		var st Status
		if json.Unmarshal([]byte(s), &st) == nil {
			return Line{Kind: LineStatus, Status: st}
		}
	case "summary":
		var su Summary
		if json.Unmarshal([]byte(s), &su) == nil {
			return Line{Kind: LineSummary, Summary: su}
		}
	case "error":
		var e struct {
			Error struct {
				Message string `json:"message"`
			} `json:"error"`
			During string `json:"during"`
			Item   string `json:"item"`
		}
		if json.Unmarshal([]byte(s), &e) == nil {
			return Line{Kind: LineError, Message: e.Error.Message, During: e.During, Item: e.Item}
		}
	case "exit_error":
		var e struct {
			Code    int    `json:"code"`
			Message string `json:"message"`
		}
		if json.Unmarshal([]byte(s), &e) == nil {
			return Line{Kind: LineExitError, Code: e.Code, Message: e.Message}
		}
	}
	return Line{Kind: LineOther, Text: s}
}

// Exit codes of restic 0.20.0 (docs above; B3 tested all but 2).
const (
	ExitOK          = 0
	ExitFatal       = 1
	ExitRuntime     = 2
	ExitIncomplete  = 3
	ExitRepoMissing = 10
	ExitLocked      = 11
	ExitPassword    = 12
	ExitInterrupted = 130
	ExitKilled      = 137 // SIGKILL (128 + 9), reported by Docker
)

// PreflightFailure maps the exit code of the preflight probe ("restic snapshots").
func PreflightFailure(code int) agentv1.BackupFailure {
	switch code {
	case ExitOK:
		return agentv1.BackupFailure_BACKUP_FAILURE_NONE
	case ExitRepoMissing:
		return agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_REPO_MISSING
	case ExitLocked:
		return agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_LOCKED
	case ExitPassword:
		return agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_PASSWORD
	default:
		return agentv1.BackupFailure_BACKUP_FAILURE_PREFLIGHT_FAILED
	}
}

// CopyOutcome maps the exit code of "restic backup" when the agent did not
// interrupt it: 0 and 3 succeed (3 = incomplete, snapshot written), anything
// else is a copy failure. Interruptions by the agent (cancel, downtime limit,
// unreachable repository) are mapped by the executor, which knows who signalled.
func CopyOutcome(code int) (ok, complete bool) {
	switch code {
	case ExitOK:
		return true, true
	case ExitIncomplete:
		return true, false
	default:
		return false, false
	}
}
