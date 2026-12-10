package backup

import (
	"strings"
	"testing"
	"unicode/utf8"

	"github.com/moby/moby/api/types/container"
	"google.golang.org/protobuf/proto"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// ---------------------------------------------------------------- UTF-8

func TestTruncateKeepsValidUTF8(t *testing.T) {
	// Byte 256 falls inside a 2-byte rune: "a" shifts every "é" by one byte.
	out := "a" + strings.Repeat("é", 200)
	st := statusOf(container.InspectResponse{State: &container.State{Health: &container.Health{
		Status: "unhealthy", Log: []*container.HealthcheckResult{{Output: out}}}}})
	if !utf8.ValidString(st.LastHealthOutput) || len(st.LastHealthOutput) > MaxHealthOutput || len(st.LastHealthOutput) < MaxHealthOutput-1 {
		t.Fatalf("health output %d bytes, valid %v", len(st.LastHealthOutput), utf8.ValidString(st.LastHealthOutput))
	}
	for _, in := range []string{"ok\xff\xfe tail", strings.Repeat("\xff", 300), "x\xc3", strings.Repeat("€", 100)} {
		for _, f := range []func(string, int) string{clip, truncate} {
			got := f(in, 100)
			if !utf8.ValidString(got) || len(got) > 100 {
				t.Fatalf("%q -> %q", in, got)
			}
		}
	}
	// Text after an invalid byte is kept (replaced, not dropped).
	if got := clip("ok\xff tail", 100); got != "ok� tail" {
		t.Fatalf("clip %q", got)
	}
}

func TestLogBookInvalidUTF8(t *testing.T) {
	j, _ := OpenJournal(t.TempDir(), nil)
	var link Link
	sent := 0
	link.Set(func(f *agentv1.Frame) error {
		if _, err := proto.Marshal(f); err != nil {
			t.Fatalf("frame not encodable: %v", err)
		}
		sent += len(f.GetLogLines().GetLines())
		return nil
	})
	lb := &LogBook{Journal: j, Link: &link, Clock: realClock{}}
	lb.Open("op-1")
	lb.Add("op-1", agentv1.LogLevel_LOG_LEVEL_INFO, "restic: plain stderr \xff\xfe line")
	lb.Add("op-1", agentv1.LogLevel_LOG_LEVEL_INFO, "next")
	lb.Flush()
	if sent != 2 {
		t.Fatalf("sent %d", sent)
	}
}

func TestInvalidUTF8HealthOutputIsReported(t *testing.T) {
	e := newFakeStack()
	e.script = okScript
	e.ctrs["id-db"].unhealthyAlways = true
	e.ctrs["id-db"].healthOutput = "short \xc3 output" // what a byte cut used to leave
	h := newHarness(t, e)                              // the harness encodes every frame
	h.handle("op-u", params(func(p *agentv1.BackupParams) { p.HealthTimeoutS = 1 }))
	r := h.result("op-u")
	if r.GetBackup().GetFailure() != agentv1.BackupFailure_BACKUP_FAILURE_RESTART_UNHEALTHY {
		t.Fatalf("result %v", r)
	}
	en, err := h.ex.Journal.Load("op-u")
	if err != nil || len(en.Result) == 0 {
		t.Fatalf("result not journaled: %v", err)
	}
}
