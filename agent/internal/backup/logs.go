package backup

import (
	"context"
	"errors"
	"log/slog"
	"slices"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// Sender sends one frame on the current connection.
type Sender = func(*agentv1.Frame) error

// ErrOffline is returned by Link.Send while no connection is open.
var ErrOffline = errors.New("no connection to the central")

// Link holds the send function of the current connection. Operations outlive
// connections, so they send through the link, never through a connection directly.
type Link struct {
	mu   sync.Mutex
	send Sender
}

// Set installs the send function of a new connection (nil when it closed).
func (l *Link) Set(send Sender) {
	l.mu.Lock()
	l.send = send
	l.mu.Unlock()
}

// Send sends f on the current connection, or returns ErrOffline.
func (l *Link) Send(f *agentv1.Frame) error {
	l.mu.Lock()
	send := l.send
	l.mu.Unlock()
	if send == nil {
		return ErrOffline
	}
	return send(f)
}

// Log limits (design "Logs and progress").
const (
	MaxLogText      = 1024
	MaxLogLines     = 10000
	logBatchLines   = 200
	logResendAfter  = 60 * time.Second
	withheldLogText = "[line withheld: it contained a secret]"
)

type opLog struct {
	seq      uint64      // last assigned
	acked    uint64      // last acknowledged by the central
	sentUpTo uint64      // last sent on the current connection
	sentAt   time.Time   // when sentUpTo last moved
	pending  []LogRecord // assigned, acked excluded, oldest first
	unsynced int         // records at the end of pending not yet on disk
	count    int
	dropped  bool
	secrets  []string
}

// LogBook numbers, persists and sends the log lines of the long operations.
// A line is appended to <id>.log and synced before it is sent, so after an
// agent restart the numbering continues from the file and a sequence number is
// never reused with a different text. Lines are resent after each reconnection
// from the last sequence the central acknowledged (Welcome.log_acks, LogAck).
type LogBook struct {
	Journal *Journal
	Link    *Link
	Clock   Clock
	Log     *slog.Logger

	mu  sync.Mutex
	ops map[string]*opLog
}

func (lb *LogBook) init() {
	if lb.ops == nil {
		lb.ops = map[string]*opLog{}
	}
}

// Open prepares the log of an operation, loading the lines already on disk
// (after an agent restart). secrets are never logged: a line containing one is
// withheld (last guard; the code never builds such a line).
func (lb *LogBook) Open(id string, secrets ...string) {
	lb.mu.Lock()
	defer lb.mu.Unlock()
	lb.init()
	ol := lb.ops[id]
	if ol == nil {
		ol = &opLog{}
		recs, err := lb.Journal.ReadLogs(id)
		if err != nil && lb.Log != nil {
			lb.Log.Warn("operation log unreadable", "operation_id", id, "error", err.Error())
		}
		for _, r := range recs {
			if r.Seq > ol.seq {
				ol.seq = r.Seq
			}
		}
		ol.pending = recs
		ol.count = len(recs)
		lb.ops[id] = ol
	}
	for _, s := range secrets {
		if s != "" {
			ol.secrets = append(ol.secrets, s)
		}
	}
}

// Add numbers one line. It is written to disk and sent by Flush (every second
// and at each step boundary).
func (lb *LogBook) Add(id string, level agentv1.LogLevel, text string) {
	lb.mu.Lock()
	defer lb.mu.Unlock()
	lb.init()
	ol := lb.ops[id]
	if ol == nil {
		return
	}
	if ol.dropped {
		return
	}
	for _, s := range ol.secrets {
		if strings.Contains(text, s) {
			text, level = withheldLogText, agentv1.LogLevel_LOG_LEVEL_WARN
			break
		}
	}
	text = clip(text, MaxLogText)
	if ol.count >= MaxLogLines-1 {
		text, level, ol.dropped = "log limit reached: further lines of this operation are dropped", agentv1.LogLevel_LOG_LEVEL_WARN, true
	}
	ol.seq++
	ol.count++
	ol.pending = append(ol.pending, LogRecord{Seq: ol.seq, At: lb.Clock.Now().UnixMilli(), Level: int32(level), Text: text})
	ol.unsynced++
}

// clip keeps one line of valid UTF-8, at most n bytes. Every text that goes
// into a frame passes here or through truncate: proto3 and protojson refuse a
// string that is not valid UTF-8, and the frame would then never be sent.
func clip(s string, n int) string {
	s = strings.ReplaceAll(s, "\r", "")
	s = strings.ReplaceAll(s, "\n", " ")
	return truncate(s, n)
}

// truncate makes s valid UTF-8 (invalid bytes become U+FFFD), then cuts it to
// at most n bytes on a rune boundary. The order matters: U+FFFD is 3 bytes.
func truncate(s string, n int) string {
	s = strings.ToValidUTF8(s, "\uFFFD")
	if len(s) <= n {
		return s
	}
	i := n
	for i > 0 && !utf8.RuneStart(s[i]) {
		i--
	}
	return s[:i]
}

// Flush writes the new lines to disk and sends what the central has not seen.
func (lb *LogBook) Flush() {
	lb.mu.Lock()
	defer lb.mu.Unlock()
	lb.init()
	now := lb.Clock.Now()
	for _, id := range sortedKeys(lb.ops) {
		ol := lb.ops[id]
		if ol.unsynced > 0 {
			recs := ol.pending[len(ol.pending)-ol.unsynced:]
			if err := lb.Journal.AppendLogs(id, recs); err != nil {
				if lb.Log != nil {
					lb.Log.Warn("operation log not written; lines kept in memory", "operation_id", id, "error", err.Error())
				}
				continue // never send a line that is not on disk
			}
			ol.unsynced = 0
		}
		if ol.sentUpTo > ol.acked && now.Sub(ol.sentAt) > logResendAfter {
			ol.sentUpTo = ol.acked // no LogAck: send again
		}
		var batch []*agentv1.LogLine
		for _, r := range ol.pending {
			if r.Seq <= ol.sentUpTo {
				continue
			}
			batch = append(batch, &agentv1.LogLine{Seq: r.Seq, AtUnixMs: r.At, Level: agentv1.LogLevel(r.Level), Text: r.Text})
			if len(batch) == logBatchLines {
				if !lb.sendBatch(id, ol, batch, now) {
					break
				}
				batch = nil
			}
		}
		if len(batch) > 0 {
			lb.sendBatch(id, ol, batch, now)
		}
	}
}

func (lb *LogBook) sendBatch(id string, ol *opLog, batch []*agentv1.LogLine, now time.Time) bool {
	err := lb.Link.Send(&agentv1.Frame{Body: &agentv1.Frame_LogLines{LogLines: &agentv1.LogLines{OperationId: id, Lines: batch}}})
	if err != nil {
		return false
	}
	ol.sentUpTo = batch[len(batch)-1].Seq
	ol.sentAt = now
	return true
}

// Ack records the central's acknowledgement of every line up to seq.
func (lb *LogBook) Ack(id string, seq uint64) {
	lb.mu.Lock()
	defer lb.mu.Unlock()
	lb.init()
	if ol := lb.ops[id]; ol != nil {
		ol.ack(seq)
	}
}

func (ol *opLog) ack(seq uint64) {
	if seq <= ol.acked {
		return
	}
	ol.acked = min(seq, ol.seq)
	i := 0
	for i < len(ol.pending)-ol.unsynced && ol.pending[i].Seq <= ol.acked {
		i++
	}
	ol.pending = slices.Clone(ol.pending[i:])
	if ol.sentUpTo < ol.acked {
		ol.sentUpTo = ol.acked
	}
}

// Connected resets the send position after a reconnection: lines after the
// acknowledged sequence of each operation (Welcome.log_acks) are sent again.
func (lb *LogBook) Connected(acks map[string]uint64) {
	lb.mu.Lock()
	defer lb.mu.Unlock()
	for id, ol := range lb.ops {
		ol.sentUpTo = ol.acked
		if a, ok := acks[id]; ok {
			ol.ack(a)
		}
	}
}

// Done reports whether every line of id is acknowledged.
func (lb *LogBook) Done(id string) bool {
	lb.mu.Lock()
	defer lb.mu.Unlock()
	ol := lb.ops[id]
	return ol == nil || (ol.acked >= ol.seq && ol.unsynced == 0)
}

// Forget drops an operation from memory.
func (lb *LogBook) Forget(id string) {
	lb.mu.Lock()
	defer lb.mu.Unlock()
	delete(lb.ops, id)
}

// Seq returns the last assigned sequence of id.
func (lb *LogBook) Seq(id string) uint64 {
	lb.mu.Lock()
	defer lb.mu.Unlock()
	if ol := lb.ops[id]; ol != nil {
		return ol.seq
	}
	return 0
}

// Run flushes every interval until ctx ends, then once more.
func (lb *LogBook) Run(ctx context.Context, interval time.Duration) {
	for {
		select {
		case <-ctx.Done():
			lb.Flush()
			return
		case <-lb.Clock.After(interval):
			lb.Flush()
		}
	}
}

func sortedKeys[V any](m map[string]V) []string {
	ks := make([]string, 0, len(m))
	for k := range m {
		ks = append(ks, k)
	}
	slices.Sort(ks)
	return ks
}
