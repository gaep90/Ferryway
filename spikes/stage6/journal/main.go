// Command journal is the B5 spike: a stand-in for the agent's backup journal and its
// recovery at startup. It is not product code. Only the standard library is used; Docker is
// reached through the Engine API on the mounted socket (API 1.48, the Engine 28 maximum).
//
// Modes (first argument):
//
//	agent   recover unfinished operations, then run FW_RUN_OP once (at most once per id)
//	show    print the journal files
//	stress  rewrite one journal file in a loop (torn-write test)
//	check   verify the stress file parses and remove stale temporary files
//
// Every container name must start with "fwprep5-s6-": the spike refuses anything else.
package main

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"syscall"
	"time"
)

const (
	stateDir   = "/state/journal"
	apiPrefix  = "http://docker/v1.48"
	namePrefix = "fwprep5-s6-"
)

// Entry is one operation in the journal. It is rewritten (atomically) at every step.
type Entry struct {
	Format      int         `json:"format"`
	OperationID string      `json:"operation_id"`
	Kind        string      `json:"kind"`
	State       string      `json:"state"` // stopping | copying | starting | finished
	Outcome     string      `json:"outcome,omitempty"`
	Detail      string      `json:"detail,omitempty"`
	Containers  []Container `json:"containers"` // in stop order
	Service     string      `json:"service_container,omitempty"`
	Deadline    time.Time   `json:"downtime_deadline"`
	Events      []Event     `json:"events"`
	Seq         uint64      `json:"seq"`
	UpdatedAt   time.Time   `json:"updated_at"`
	Reported    bool        `json:"reported"` // central acknowledged the outcome (Resync)
}

// Container records what the agent needs to put a container back.
type Container struct {
	ID            string `json:"id"`
	Name          string `json:"name"`
	WasRunning    bool   `json:"was_running"`
	StoppedByUs   bool   `json:"stopped_by_agent"`
	RestartPolicy string `json:"restart_policy"`
}

// Event is an append-only step log inside the entry (also the source of the numbered log lines).
type Event struct {
	At   time.Time `json:"at"`
	What string    `json:"what"`
}

var docker = &http.Client{Transport: &http.Transport{
	DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, "unix", "/var/run/docker.sock")
	},
}}

func api(method, path string, body any) (int, []byte, error) {
	var r io.Reader
	if body != nil {
		b, _ := json.Marshal(body)
		r = bytes.NewReader(b)
	}
	req, _ := http.NewRequest(method, apiPrefix+path, r)
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	resp, err := docker.Do(req)
	if err != nil {
		return 0, nil, err
	}
	defer resp.Body.Close()
	out, _ := io.ReadAll(resp.Body)
	return resp.StatusCode, out, nil
}

type inspect struct {
	ID    string `json:"Id"`
	Name  string
	State struct {
		Running    bool
		Restarting bool
		Status     string
	}
	HostConfig struct{ RestartPolicy struct{ Name string } }
}

func inspectC(name string) (*inspect, error) {
	if !strings.HasPrefix(name, namePrefix) {
		return nil, fmt.Errorf("refused: %q is not a test container", name)
	}
	code, b, err := api("GET", "/containers/"+name+"/json", nil)
	if err != nil {
		return nil, err
	}
	if code == 404 {
		return nil, os.ErrNotExist
	}
	if code != 200 {
		return nil, fmt.Errorf("inspect %s: HTTP %d", name, code)
	}
	var c inspect
	return &c, json.Unmarshal(b, &c)
}

// ---------------------------------------------------------------- atomic journal writes

// writeAtomic: temp file in the same directory, fsync, rename, fsync the directory. Same pattern
// as agent/internal/state.WriteFileAtomic.
func writeAtomic(path string, data []byte) error {
	dir := filepath.Dir(path)
	f, err := os.CreateTemp(dir, "."+filepath.Base(path)+".tmp-*")
	if err != nil {
		return err
	}
	tmp := f.Name()
	if _, err = f.Write(data); err == nil {
		err = f.Sync()
	}
	if cerr := f.Close(); err == nil {
		err = cerr
	}
	if err == nil {
		err = os.Rename(tmp, path)
	}
	if err != nil {
		_ = os.Remove(tmp)
		return err
	}
	d, err := os.Open(dir)
	if err != nil {
		return err
	}
	defer d.Close()
	return d.Sync()
}

func save(e *Entry, what string) {
	e.Seq++
	e.UpdatedAt = time.Now().UTC()
	if what != "" {
		e.Events = append(e.Events, Event{At: e.UpdatedAt, What: what})
		logf("op %s seq %d: %s", e.OperationID, e.Seq, what)
	}
	b, _ := json.MarshalIndent(e, "", " ")
	if err := writeAtomic(filepath.Join(stateDir, e.OperationID+".json"), b); err != nil {
		// Without a journal the agent must not stop anything; here we just stop the spike.
		fatalf("journal write failed: %v", err)
	}
}

func load() ([]*Entry, error) {
	files, _ := filepath.Glob(filepath.Join(stateDir, "*.json"))
	var out []*Entry
	for _, f := range files {
		b, err := os.ReadFile(f)
		if err != nil {
			return nil, err
		}
		var e Entry
		if err := json.Unmarshal(b, &e); err != nil {
			return nil, fmt.Errorf("%s: %w", filepath.Base(f), err)
		}
		out = append(out, &e)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].OperationID < out[j].OperationID })
	return out, nil
}

// removeStaleTemps deletes temporary files left by a write interrupted before its rename.
func removeStaleTemps() int {
	tmps, _ := filepath.Glob(filepath.Join(stateDir, ".*.tmp-*"))
	for _, t := range tmps {
		_ = os.Remove(t)
	}
	return len(tmps)
}

// ---------------------------------------------------------------- operation

func runBackup(opID string, names []string, copySeconds int, limit time.Duration) {
	e := &Entry{Format: 1, OperationID: opID, Kind: "backup", State: "stopping",
		Deadline: time.Now().Add(limit).UTC()}
	// 1. Journal first: every container and its state before anything is touched.
	for _, n := range names {
		c, err := inspectC(n)
		if err != nil {
			fatalf("%v", err)
		}
		e.Containers = append(e.Containers, Container{ID: c.ID, Name: n, WasRunning: c.State.Running && !c.State.Restarting,
			RestartPolicy: c.HostConfig.RestartPolicy.Name})
	}
	e.Service = namePrefix + "b5-svc-" + opID
	save(e, "journal written before any stop")
	// 2. Stop, recording each container as soon as the stop was requested.
	for i := range e.Containers {
		c := &e.Containers[i]
		if !c.WasRunning {
			continue
		}
		c.StoppedByUs = true
		save(e, "stopping "+c.Name)
		code, _, err := api("POST", "/containers/"+c.ID+"/stop?t=5", nil)
		if err != nil || (code != 204 && code != 304) {
			e.Detail = fmt.Sprintf("stop %s: HTTP %d %v", c.Name, code, err)
			restartAll(e, "failed")
			return
		}
	}
	// 3. Copy: a service container (busybox sleep stands in for restic). Name recorded above,
	// before it exists, so a crash between create and the next write is still covered.
	e.State = "copying"
	save(e, "starting service container "+e.Service)
	code, b, _ := api("POST", "/containers/create?name="+e.Service, map[string]any{
		"Image": "busybox:1.37", "Cmd": []string{"sleep", strconv.Itoa(copySeconds)},
		"Labels":     map[string]string{"fwprep5.check": "b5", "fwprep5.operation": opID},
		"HostConfig": map[string]any{"AutoRemove": false},
	})
	if code != 201 {
		e.Detail = fmt.Sprintf("create service container: HTTP %d %s", code, b)
		restartAll(e, "failed")
		return
	}
	api("POST", "/containers/"+e.Service+"/start", nil)
	outcome := "succeeded"
	for {
		c, err := inspectC(e.Service)
		if err != nil || !c.State.Running {
			break
		}
		if time.Now().After(e.Deadline) { // B6: downtime limit reached
			stopService(e)
			outcome, e.Detail = "failed", "downtime limit reached"
			break
		}
		time.Sleep(200 * time.Millisecond)
	}
	removeService(e)
	restartAll(e, outcome)
}

// stopService: SIGINT, wait up to 15 s, then SIGKILL (what the agent does to restic).
func stopService(e *Entry) {
	save(e, "SIGINT to "+e.Service)
	api("POST", "/containers/"+e.Service+"/kill?signal=SIGINT", nil)
	for i := 0; i < 75; i++ {
		c, err := inspectC(e.Service)
		if err != nil || !c.State.Running {
			return
		}
		time.Sleep(200 * time.Millisecond)
	}
	save(e, "SIGKILL to "+e.Service+" after 15 s")
	api("POST", "/containers/"+e.Service+"/kill", nil)
}

func removeService(e *Entry) {
	code, _, _ := api("DELETE", "/containers/"+e.Service+"?force=true", nil)
	if code == 204 {
		save(e, "service container removed")
	}
}

// restartAll: start, in reverse stop order, every container the agent stopped and that is not
// running now. Runs in every case (success, error, deadline, recovery).
func restartAll(e *Entry, outcome string) {
	e.State = "starting"
	save(e, "restarting the stack")
	for i := len(e.Containers) - 1; i >= 0; i-- {
		c := e.Containers[i]
		if !c.StoppedByUs {
			continue
		}
		now, err := inspectC(c.Name)
		switch {
		case err != nil:
			save(e, "cannot inspect "+c.Name+": "+err.Error())
		case now.State.Running:
			save(e, c.Name+" already running (restarted by Docker or by hand)")
		default:
			code, _, _ := api("POST", "/containers/"+c.ID+"/start", nil)
			save(e, fmt.Sprintf("started %s: HTTP %d", c.Name, code))
		}
	}
	e.State, e.Outcome = "finished", outcome
	save(e, "operation finished: "+outcome)
}

// recoverAll runs at every agent start, before anything else.
func recoverAll() {
	if n := removeStaleTemps(); n > 0 {
		logf("removed %d stale temporary journal file(s)", n)
	}
	entries, err := load()
	if err != nil {
		fatalf("journal unreadable: %v", err) // the real agent alerts and refuses new operations
	}
	for _, e := range entries {
		if e.State == "finished" {
			continue
		}
		save(e, "agent restarted with the operation unfinished (state "+e.State+")")
		if e.Service != "" {
			if c, err := inspectC(e.Service); err == nil {
				if c.State.Running {
					stopService(e)
				}
				removeService(e)
			}
		}
		if e.Detail == "" {
			e.Detail = "interrupted: agent or node restarted during " + e.State
		}
		restartAll(e, "failed")
	}
}

func main() {
	if len(os.Args) < 2 {
		fatalf("usage: journal agent|show|stress|check")
	}
	_ = os.MkdirAll(stateDir, 0o700)
	switch os.Args[1] {
	case "agent":
		recoverAll()
		op := os.Getenv("FW_RUN_OP")
		if _, err := os.Stat(filepath.Join(stateDir, op+".json")); op != "" && err == nil {
			logf("operation %s already in the journal: refused as duplicate", op)
		} else if op != "" {
			secs, _ := strconv.Atoi(os.Getenv("FW_COPY_SECONDS"))
			limit, err := time.ParseDuration(os.Getenv("FW_DOWNTIME_LIMIT"))
			if err != nil {
				limit = 30 * time.Minute
			}
			runBackup(op, strings.Fields(os.Getenv("FW_CONTAINERS")), secs, limit)
		}
		// Like the real agent, keep running until stopped (PID 1 needs a handler for SIGTERM).
		sig := make(chan os.Signal, 1)
		signal.Notify(sig, syscall.SIGTERM, syscall.SIGINT)
		<-sig
	case "show":
		entries, err := load()
		if err != nil {
			fatalf("%v", err)
		}
		b, _ := json.MarshalIndent(entries, "", " ")
		fmt.Println(string(b))
	case "stress":
		e := &Entry{Format: 1, OperationID: "stress", Kind: "stress", State: "copying"}
		pad := strings.Repeat("x", 64*1024) // big enough that a torn write would show
		for {
			e.Detail = pad[:int(e.Seq%7)*8192+1]
			save(e, "")
		}
	case "check":
		n := removeStaleTemps()
		b, err := os.ReadFile(filepath.Join(stateDir, "stress.json"))
		if err != nil {
			fatalf("read: %v", err)
		}
		var e Entry
		if err := json.Unmarshal(b, &e); err != nil {
			fatalf("CORRUPT: %v", err)
		}
		fmt.Printf("ok seq=%d bytes=%d stale_temps_removed=%d\n", e.Seq, len(b), n)
	default:
		fatalf("unknown mode")
	}
}

func logf(f string, a ...any) {
	fmt.Fprintf(os.Stderr, "%s %s\n", time.Now().UTC().Format("15:04:05.000"), fmt.Sprintf(f, a...))
}

func fatalf(f string, a ...any) { logf(f, a...); os.Exit(1) }
