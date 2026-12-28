package migration

import (
	"bufio"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"hash"
	"io"
	"os"
)

// Image stream framing (phase 2 design, agent point 15). The image tar follows the request
// line on the service container's stdin as frames: a 4-byte big-endian length and that many
// bytes; a zero-length frame ends the data; then one trailer JSON line {bytes, sha256, ok}.
// ok=false means the Engine's stream failed. Inside the container a FIFO carries the frames
// to "restic backup --stdin-from-command -- ferryway-agent image-relay <fifo>": restic
// 0.20.0 starts that command without its own stdin (spikes/phase2 M4: "no data read" with
// cat), and a command that exits non-zero leaves no snapshot (M4). image-relay writes the
// bytes to its stdout (restic) and exits 1 when the trailer is missing, says ok=false, or
// does not match what it relayed, so a cut stream never becomes a snapshot of a truncated
// tar (plain --stdin would, M4).

// RelayCommand is the agent subcommand restic runs as its stdin command.
const RelayCommand = "image-relay"

const maxFrame = 1 << 20

// relayCut is added to the FIFO's name for the file image-relay leaves when the stream itself was
// bad: restic's exit code is 1 both then and when restic fails on its own.
const relayCut = ".cut"

// Trailer ends a framed stream.
type Trailer struct {
	Bytes  uint64 `json:"bytes"`
	SHA256 string `json:"sha256"`
	OK     bool   `json:"ok"`
}

// frameWriter frames a stream and counts it.
type frameWriter struct {
	w     io.Writer
	n     uint64
	h     hash.Hash
	ended bool
}

func newFrameWriter(w io.Writer) *frameWriter { return &frameWriter{w: w, h: sha256.New()} }

func (f *frameWriter) Write(p []byte) (int, error) {
	done := 0
	for len(p) > 0 {
		chunk := p[:min(len(p), maxFrame)]
		var hdr [4]byte
		binary.BigEndian.PutUint32(hdr[:], uint32(len(chunk)))
		if _, err := f.w.Write(hdr[:]); err != nil {
			return done, err
		}
		if _, err := f.w.Write(chunk); err != nil {
			return done, err
		}
		f.h.Write(chunk)
		f.n += uint64(len(chunk))
		done += len(chunk)
		p = p[len(chunk):]
	}
	return done, nil
}

// Close writes the end frame and the trailer; ok=false marks a failed source stream.
func (f *frameWriter) Close(ok bool) (Trailer, error) {
	t := Trailer{Bytes: f.n, SHA256: hex.EncodeToString(f.h.Sum(nil)), OK: ok}
	if f.ended {
		return t, nil
	}
	f.ended = true
	if _, err := f.w.Write([]byte{0, 0, 0, 0}); err != nil {
		return t, err
	}
	b, _ := json.Marshal(t)
	_, err := f.w.Write(append(b, '\n'))
	return t, err
}

// errRelay: the framed stream is cut, malformed, or does not match its trailer.
var errRelay = errors.New("image stream incomplete")

// unframe copies the frames of r to w and checks the trailer.
func unframe(r io.Reader, w io.Writer) (Trailer, error) {
	br := bufio.NewReaderSize(r, 64<<10)
	h := sha256.New()
	var n uint64
	buf := make([]byte, maxFrame)
	for {
		var hdr [4]byte
		if _, err := io.ReadFull(br, hdr[:]); err != nil {
			return Trailer{}, errRelay
		}
		size := binary.BigEndian.Uint32(hdr[:])
		if size == 0 {
			break
		}
		if size > maxFrame {
			return Trailer{}, errRelay
		}
		if _, err := io.ReadFull(br, buf[:size]); err != nil {
			return Trailer{}, errRelay
		}
		h.Write(buf[:size])
		n += uint64(size)
		if _, err := w.Write(buf[:size]); err != nil {
			return Trailer{}, err
		}
	}
	line, err := br.ReadBytes('\n')
	if err != nil && len(line) == 0 {
		return Trailer{}, errRelay
	}
	var t Trailer
	if json.Unmarshal(line, &t) != nil || !t.OK || t.Bytes != n || t.SHA256 != hex.EncodeToString(h.Sum(nil)) {
		return t, errRelay
	}
	return t, nil
}

// RelayMain is "ferryway-agent image-relay <fifo>": the frames of the FIFO to stdout. Exit 0
// only for a complete stream that matches its trailer.
func RelayMain(args []string, stdout io.Writer, stderr io.Writer) int {
	if len(args) != 1 {
		fmt.Fprintln(stderr, "usage: image-relay <fifo>")
		return 2
	}
	f, err := os.Open(args[0])
	if err != nil {
		fmt.Fprintln(stderr, "image-relay: cannot open the stream")
		return 1
	}
	defer f.Close()
	bw := bufio.NewWriterSize(stdout, 256<<10)
	if _, err := unframe(f, bw); err != nil {
		if errors.Is(err, errRelay) {
			if c, cerr := os.Create(args[0] + relayCut); cerr == nil {
				_ = c.Close()
			}
		}
		fmt.Fprintln(stderr, "image-relay: "+err.Error())
		return 1
	}
	if err := bw.Flush(); err != nil {
		return 1
	}
	return 0
}
