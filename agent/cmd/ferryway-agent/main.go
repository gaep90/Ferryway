// Command ferryway-agent runs on each Docker node and executes the fixed
// operations requested by the Ferryway central.
//
// Stage 3: enrolment with the one-time token, the channel to the central
// (handshake, heartbeats, certificate renewal) and the Docker health check.
// Stage 4: the inventory and definition.read operations. The subcommand
// "definition-helper" runs inside a service container (internal/definition).
// Stage 6: the backup operation (internal/backup); the subcommand
// "backup-helper" runs inside its service container and execs restic.
// Stage 10: the restore.* operations; "restore-helper" runs inside their service
// containers (internal/restore).
// Phase 2: the migration operations (internal/migration); "migration-helper" runs
// inside their service containers and "image-relay" is restic's stdin command there.
package main

import (
	"bytes"
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"log/slog"
	"os"
	"os/signal"
	"path/filepath"
	"runtime"
	"syscall"
	"time"

	"github.com/moby/moby/client"

	"ferryway/agent/internal/backup"
	"ferryway/agent/internal/channel"
	"ferryway/agent/internal/config"
	"ferryway/agent/internal/definition"
	"ferryway/agent/internal/dockerx"
	"ferryway/agent/internal/enroll"
	"ferryway/agent/internal/inventory"
	"ferryway/agent/internal/longslot"
	"ferryway/agent/internal/migration"
	"ferryway/agent/internal/ops"
	"ferryway/agent/internal/restore"
	"ferryway/agent/internal/selfupdate"
	"ferryway/agent/internal/state"
	"ferryway/agent/internal/svc"
	"ferryway/agent/internal/tlsclient"
	"ferryway/agent/internal/version"
)

func main() {
	if len(os.Args) > 1 && os.Args[1] == definition.HelperCommand {
		// Inside the service container: one request on stdin, one document on stdout.
		os.Exit(definition.HelperMain(os.Stdin, os.Stdout, definition.ComposeBinary))
	}
	if len(os.Args) > 1 && os.Args[1] == backup.HelperCommand {
		// Inside the backup service container: secrets on stdin, then exec restic.
		os.Exit(backup.HelperMain(os.Args[2:], os.Stdin, os.Stderr, backup.HelperRunDir, nil))
	}
	if len(os.Args) > 1 && os.Args[1] == restore.HelperCommand {
		// Inside a restore service container (internal/restore).
		os.Exit(restore.HelperMain(os.Args[2:], os.Stdin, os.Stdout))
	}
	if len(os.Args) > 1 && os.Args[1] == migration.HelperCommand {
		// Inside a migration service container (internal/migration).
		os.Exit(migration.HelperMain(os.Args[2:], os.Stdin, os.Stdout, os.Stderr))
	}
	if len(os.Args) > 1 && os.Args[1] == migration.RelayCommand {
		// restic's --stdin-from-command inside the image export's service container.
		os.Exit(migration.RelayMain(os.Args[2:], os.Stdout, os.Stderr))
	}
	if len(os.Args) > 1 && os.Args[1] == selfupdate.HelperCommand {
		// Inside the service container that replaces the agent (internal/selfupdate).
		os.Exit(updateHelper())
	}
	os.Exit(run(os.Args[1:], os.Getenv, os.Stdout, os.Stderr))
}

func updateHelper() int {
	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()
	dc, err := dockerx.NewClient()
	if err != nil {
		fmt.Fprintln(os.Stderr, "ferryway-agent:", err)
		return 1
	}
	defer dc.Close()
	return selfupdate.HelperMain(ctx, dc, os.Getenv(config.EnvStateDir))
}

func run(args []string, getenv func(string) string, stdout, stderr io.Writer) int {
	cfg, err := config.Load(args, getenv)
	if errors.Is(err, flag.ErrHelp) {
		return 0
	}
	if err != nil {
		fmt.Fprintln(stderr, "ferryway-agent:", err)
		return 2
	}
	if cfg.ShowVersion {
		fmt.Fprintln(stdout, version.Version)
		return 0
	}
	// Logs: JSON on stdout. Nothing below logs the token, keys or certificates.
	log := slog.New(slog.NewJSONHandler(stdout, &slog.HandlerOptions{Level: cfg.LogLevel}))

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGTERM, syscall.SIGINT)
	defer stop()
	go func() {
		<-ctx.Done()
		stop() // a second signal terminates immediately
	}()

	log.Info("ferryway agent starting", "version", version.Version, "central", cfg.CentralURL.Host,
		"state_dir", cfg.StateDir, "architecture", runtime.GOARCH)
	if err := serve(ctx, cfg, log); err != nil {
		log.Error("agent stopped with an error", "error", err.Error())
		return 1
	}
	log.Info("ferryway agent stopped")
	return 0
}

func serve(ctx context.Context, cfg *config.Config, log *slog.Logger) error {
	store, err := state.Open(cfg.StateDir)
	if err != nil {
		return err
	}
	dc, err := dockerx.NewClient()
	if err != nil {
		return fmt.Errorf("docker client: %w", err)
	}
	defer dc.Close()
	mon := dockerx.NewMonitor(dc, log.With("component", "docker"))
	monCtx, stopMon := context.WithCancel(ctx)
	monDone := make(chan struct{})
	go func() {
		defer close(monDone)
		mon.Run(monCtx)
	}()
	defer func() {
		stopMon()
		<-monDone
	}()
	firstCtx, cancel := context.WithTimeout(ctx, 15*time.Second)
	mon.WaitFirst(firstCtx)
	cancel()

	nodeName := func() string {
		if cfg.NodeName != "" {
			return cfg.NodeName
		}
		if n := mon.Snapshot().Name; n != "" {
			return n
		}
		n, _ := os.Hostname()
		return n
	}

	if store.Enrolled() {
		if !cfg.EnrollToken.Empty() {
			log.Info("enrolment token ignored: this node is already enrolled (remove the state volume to enrol again)")
		}
		if err := checkStoredCA(store, cfg.CAFingerprint); err != nil {
			return err
		}
	} else {
		if err := enrol(ctx, cfg, store, mon, nodeName, log); err != nil {
			return err
		}
		if ctx.Err() != nil {
			return nil
		}
	}

	scanner := &inventory.Scanner{API: dc, Hostname: os.Hostname}
	// One long operation per node: the backup and the restore operations share one slot.
	slot := &longslot.Slot{}
	executor, err := newExecutor(cfg, store, dc, scanner, log.With("component", "backup"))
	if err != nil {
		return err
	}
	// Journal recovery before the channel opens: restart stacks left stopped
	// by an interrupted backup (design "Journal").
	if err := executor.Recover(ctx); err != nil {
		return err
	}
	execCtx, stopExec := context.WithCancel(ctx)
	executor.Slot = slot
	executor.Start(execCtx)
	defer func() {
		stopExec()
		waitExecutor(executor, log)
	}()
	// Restore and stack operations share the stage 6 journal (results, holds) and its
	// numbered logs (stage 10 integrator notes 2 and 5).
	restoreLog := log.With("component", "restore")
	restorer := &restore.Executor{API: dc, Scanner: scanner, Identity: store.LoadIdentity, StateDir: store.Dir(),
		Log: restoreLog, Slot: slot, Journal: executor.Journal,
		Logs: &backup.LogBook{Journal: executor.Journal, Link: &backup.Link{}, Clock: backup.SystemClock, Log: restoreLog}}
	// Phase 2 operations run through the restore executor (registered before its recovery,
	// so an interrupted one gets its typed result).
	(&migration.Ops{R: restorer, API: dc, Scanner: scanner, Log: log.With("component", "migration"),
		NodeID: executor.NodeID}).Register()
	// Phase 3: the agent replaces itself. Before the journal's recovery, which asks it how an
	// update that was running ended.
	updater := &selfupdate.Service{API: dc, Scanner: scanner, Dir: store.Dir(), Log: log.With("component", "update"),
		AnyHold: restorer.RestartReleases}
	updater.Register(restorer)
	updater.Recover(ctx)
	// Before the channel opens: leftover service containers, interrupted operations, and
	// the stack holds (an in-place hold is released at once: guaranteed restart).
	if _, err := restorer.RecoverAll(ctx); err != nil {
		log.Warn("could not check for leftover restore service containers", "error", err.Error())
	}
	executor.Held = restorer.Held
	executor.RelocateHold = func(key, hold string) bool { _, ok := restorer.RelocateHold(key, hold); return ok }
	go restorer.RunHolds(execCtx)
	go restorer.Logs.Run(execCtx, time.Second)
	dispatcher := &ops.Dispatcher{
		Inventory:   &inventory.Collector{Scanner: scanner},
		Definitions: &definition.Reader{Scanner: scanner, Runner: &svc.Runner{API: dc}},
		Restore:     restorer,
		Log:         log.With("component", "ops"),
		Backup:      executor,
	}
	ch := channel.New(channel.Options{
		URL:        cfg.ChannelURL(),
		ServerName: cfg.ServerName(),
		Store:      store,
		Docker:     mon,
		NodeName:   nodeName,
		Log:        log.With("component", "channel"),
		Ops:        dispatcher,
		Long:       executor,
		Welcomed:   updater.Welcomed,
	})
	// On SIGTERM the running restore is cancelled first (its service container stopped
	// and removed) while the channel stays open, so its result can still be sent; the
	// budget fits docker stop's default 10 s before SIGKILL
	// (https://docs.docker.com/reference/cli/docker/container/stop/).
	chCtx, closeChannel := context.WithCancel(context.WithoutCancel(ctx))
	defer closeChannel()
	go func() {
		select {
		case <-ctx.Done():
		case <-chCtx.Done():
			return
		}
		sctx, cancel := context.WithTimeout(context.Background(), restoreStopBudget)
		restorer.Shutdown(sctx)
		cancel()
		closeChannel()
	}()
	return ch.Run(chCtx)
}

// shutdownWait bounds the wait for a backup to restart its stack at shutdown.
// Docker may kill the agent sooner (docker stop: 10 s by default); the journal
// recovery at the next start then restarts the stack.
const shutdownWait = 2 * time.Minute

func waitExecutor(ex *backup.Executor, log *slog.Logger) {
	done := make(chan struct{})
	go func() {
		ex.Wait()
		close(done)
	}()
	select {
	case <-done:
	case <-time.After(shutdownWait):
		log.Warn("stopping before the backup finished restarting its stack; the next start recovers it")
	}
}

func newExecutor(cfg *config.Config, store *state.Store, dc *client.Client, scanner *inventory.Scanner,
	log *slog.Logger) (*backup.Executor, error) {
	journal, err := backup.OpenJournal(filepath.Join(cfg.StateDir, "journal"), nil)
	if err != nil {
		return nil, err
	}
	id, err := store.LoadIdentity()
	if err != nil {
		return nil, fmt.Errorf("load node identity: %w", err)
	}
	nodeID := id.NodeID
	return &backup.Executor{
		Engine:         &backup.DockerEngine{API: dc},
		Scan:           scanner.Scan,
		Journal:        journal,
		Log:            log,
		NodeID:         func() string { return nodeID },
		RepositoryBase: cfg.CentralURL,
		TLS: func() ([]byte, []byte, error) {
			// Read at each run: a renewal may have replaced the certificate.
			id, err := store.LoadIdentity()
			if err != nil {
				return nil, nil, err
			}
			key, err := state.EncodeKey(id.Key)
			if err != nil {
				return nil, nil, err
			}
			client := append(append([]byte{}, id.CertPEM...), key...)
			return state.EncodeCertPEM(id.CA), client, nil
		},
	}, nil
}

// restoreStopBudget bounds the wait for a cancelled restore when the agent stops.
const restoreStopBudget = 7 * time.Second

// checkStoredCA refuses to start when the fingerprint given on the command
// line names a different CA than the one stored at enrolment.
func checkStoredCA(store *state.Store, pin []byte) error {
	if pin == nil {
		return nil
	}
	ca, err := store.LoadCA()
	if err != nil {
		return fmt.Errorf("read stored CA certificate: %w", err)
	}
	if !bytes.Equal(tlsclient.Fingerprint(ca), pin) {
		return errors.New("the CA fingerprint given does not match the CA stored at enrolment; " +
			"this state volume belongs to another central: remove it to enrol again")
	}
	return nil
}

func enrol(ctx context.Context, cfg *config.Config, store *state.Store, mon *dockerx.Monitor,
	nodeName func() string, log *slog.Logger) error {
	if cfg.EnrollToken.Empty() {
		return fmt.Errorf("this node is not enrolled and no enrolment token is set (%s)", config.EnvEnrollToken)
	}
	if cfg.CAFingerprint == nil {
		return fmt.Errorf("this node is not enrolled and no CA fingerprint is set (%s)", config.EnvCAFingerprint)
	}
	e := &enroll.Enroller{
		Endpoint:   cfg.Endpoint(enroll.Path),
		ServerName: cfg.ServerName(),
		Pin:        cfg.CAFingerprint,
		Token:      cfg.EnrollToken,
		Store:      store,
		Log:        log.With("component", "enroll"),
	}
	err := e.Run(ctx, func() enroll.Facts {
		h := mon.Snapshot()
		return enroll.Facts{NodeName: nodeName(), AgentVersion: version.Version, DockerVersion: h.Version,
			DockerEngineID: h.EngineID, Architecture: runtime.GOARCH}
	})
	if errors.Is(err, enroll.ErrTokenRejected) {
		// The token is burnt: retrying or restarting cannot help. Stay idle so a
		// restart policy does not hammer the central with a dead token.
		log.Error(err.Error() + ". Create a new enrolment command in the web interface and run it again; this agent stays idle.")
		<-ctx.Done()
		return nil
	}
	if ctx.Err() != nil {
		return nil
	}
	return err
}
