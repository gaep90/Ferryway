package backup

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"io/fs"
	"math"
	"math/rand/v2"
	"os"
	"path/filepath"
	"slices"
	"time"

	"golang.org/x/sys/unix"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// When every file must be read again after the stop, the stack stays stopped about as long as
// the disk takes to read its data. The agent weighs the data and times a read of it, stack
// running, and does not stop a stack that would stay stopped longer than its limit: the
// administrator raises the limit first (owner decision of 30 Dec).

// measureCommand is the helper's own command: weigh the data and time a read, no restic.
const measureCommand = "measure"

const (
	measureWalk  = 45 * time.Second // longest walk; past it the weight is a lower bound
	measureRead  = 10 * time.Second // longest timed read
	measureBytes = 4 << 30          // most bytes read
	measurePiece = 64 << 20         // most bytes of one file
	measureFiles = 512              // files sampled
	measureWait  = 2 * time.Minute  // the whole service container
)

// Measure is what the helper prints.
type Measure struct {
	Bytes     uint64 `json:"bytes"`
	Files     uint64 `json:"files"`
	Complete  bool   `json:"complete"`
	ReadBytes uint64 `json:"read_bytes"`
	ReadMs    int64  `json:"read_ms"`
}

// expected is how long reading size bytes takes at the measured speed; 0 when not measured.
func (m *Measure) expected(size uint64) time.Duration {
	if m == nil || m.ReadBytes == 0 || m.ReadMs <= 0 {
		return 0
	}
	ms := float64(size) / float64(m.ReadBytes) * float64(m.ReadMs)
	return time.Duration(min(ms, float64(math.MaxInt64/int64(time.Millisecond)))) * time.Millisecond
}

type sampled struct {
	path string
	size int64
	key  float64
}

// measureTree weighs root and times a read of a sample of its files. A file is drawn with a
// chance in proportion to its size, since the time goes where the bytes are.
func measureTree(root string, walk, read time.Duration) Measure {
	var m Measure
	var sample []sampled
	started := time.Now()
	m.Complete = true
	_ = filepath.WalkDir(root, func(path string, d fs.DirEntry, err error) error {
		if time.Since(started) > walk {
			m.Complete = false
			return filepath.SkipAll
		}
		if err != nil || !d.Type().IsRegular() {
			return nil // unreadable or special: the copy itself reports it
		}
		info, err := d.Info()
		if err != nil {
			return nil
		}
		m.Files++
		m.Bytes += uint64(info.Size())
		if info.Size() == 0 {
			return nil
		}
		s := sampled{path: path, size: info.Size(), key: math.Log(1-rand.Float64()) / float64(info.Size())}
		if len(sample) < measureFiles {
			sample = append(sample, s)
			return nil
		}
		low := 0
		for i := range sample {
			if sample[i].key < sample[low].key {
				low = i
			}
		}
		if s.key > sample[low].key {
			sample[low] = s
		}
		return nil
	})
	slices.SortFunc(sample, func(a, b sampled) int {
		if a.key > b.key {
			return -1
		}
		return 1
	})
	buf := make([]byte, 1<<20)
	begun := time.Now()
	for _, s := range sample {
		if time.Since(begun) > read || m.ReadBytes >= measureBytes {
			break
		}
		m.ReadBytes += readPiece(s, buf, begun.Add(read))
	}
	m.ReadMs = max(time.Since(begun).Milliseconds(), 1)
	return m
}

// readPiece reads and hashes, as restic does, up to measurePiece bytes of a file from a random
// place, from the disk and not from memory.
func readPiece(s sampled, buf []byte, until time.Time) uint64 {
	f, err := os.Open(s.path)
	if err != nil {
		return 0
	}
	defer f.Close()
	if s.size > measurePiece {
		_, _ = f.Seek(rand.Int64N(s.size-measurePiece), io.SeekStart)
	}
	// Clean pages leave the memory; dirty ones stay, and are few.
	_ = unix.Fadvise(int(f.Fd()), 0, 0, unix.FADV_DONTNEED)
	h := sha256.New()
	var n uint64
	for n < measurePiece && time.Now().Before(until) {
		k, err := f.Read(buf)
		_, _ = h.Write(buf[:k])
		n += uint64(k)
		if err != nil {
			break
		}
	}
	return n
}

func measureMain(root string, stdout io.Writer) int {
	if err := json.NewEncoder(stdout).Encode(measureTree(root, measureWalk, measureRead)); err != nil {
		return 2
	}
	return 0
}

// measure runs the helper's measure on the stack's data; nil when it did not answer. It never
// fails a backup: the downtime limit still protects the stack.
func (e *Executor) measure(r *run) *Measure {
	cmd := append(slices.Clone(e.Service.HelperCmd), measureCommand, DataRoot)
	svc, err := e.runContainer(r, "-measure", cmd, []byte("{}"), r.plan.Mounts)
	if err != nil {
		e.logf(r, agentv1.LogLevel_LOG_LEVEL_WARN, "the data could not be measured: %s", short(err))
		return nil
	}
	defer e.removeService(svc.ID())
	var out []byte
	outDone := make(chan struct{})
	go func() {
		defer close(outDone)
		out, _ = io.ReadAll(io.LimitReader(svc.Stdout(), 64<<10))
		_, _ = io.Copy(io.Discard, svc.Stdout())
	}()
	errDone := make(chan struct{})
	go func() {
		defer close(errDone)
		_, _ = io.Copy(io.Discard, svc.Stderr())
	}()
	code := -1
	select {
	case code = <-svc.Done():
	case <-r.ctx.Done():
		_, _ = e.stopService(svc)
	case <-e.Clock.After(measureWait):
		_, _ = e.stopService(svc)
	}
	<-outDone
	<-errDone
	var m Measure
	if code != 0 || json.Unmarshal(out, &m) != nil || m.ReadMs <= 0 {
		if context.Cause(r.ctx) == nil {
			e.logf(r, agentv1.LogLevel_LOG_LEVEL_WARN, "the data could not be measured (exit %d)", code)
		}
		return nil
	}
	e.logf(r, agentv1.LogLevel_LOG_LEVEL_INFO, "the data weighs %d bytes in %d files; the disk reads %d bytes per second",
		m.Bytes, m.Files, uint64(float64(m.ReadBytes)/float64(m.ReadMs)*1000))
	return &m
}

// tooLong is the expected time stopped when it passes the limit, else 0. Asked only when every
// file is read again after the stop; hot is the pass with the stack running, once done.
func (e *Executor) tooLong(r *run, hot *Summary) time.Duration {
	if !r.p.GetCheckDowntime() || r.mig != nil || r.entry.FullCheck == "" {
		return 0
	}
	if hot != nil && time.Duration(hot.TotalDuration*float64(time.Second)) <= r.settings.DowntimeLimit {
		return 0 // it read every file, and sent it, within the limit
	}
	if r.measured == nil {
		r.measured = e.measure(r)
	}
	if r.measured == nil {
		return 0
	}
	size := r.measured.Bytes
	if hot != nil {
		size = hot.TotalBytesProcessed
	}
	d := r.measured.expected(size)
	if d <= r.settings.DowntimeLimit {
		return 0
	}
	r.expected, r.weight = d, size
	e.logf(r, agentv1.LogLevel_LOG_LEVEL_WARN, "the stack would stay stopped about %s, longer than its limit of %s: it is not stopped", d.Round(time.Second), r.settings.DowntimeLimit)
	return d
}

func expectedDetail(d time.Duration) string {
	return fmt.Sprintf("downtime_expected: %ds", int64(d.Seconds()))
}
