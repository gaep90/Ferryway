package selfupdate

import (
	"context"
	"errors"
	"log/slog"
	"os"
	"slices"
	"strings"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/distribution/reference"
	"github.com/moby/moby/client"

	"ferryway/agent/internal/inventory"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/restore"
	"ferryway/agent/internal/svc"
)

// TypeUpdate is the operation type.
const TypeUpdate = "agent.update"

const (
	updateTimeout   = 30 * time.Minute // the download, on a slow line
	handoverTimeout = 5 * time.Minute  // for the updater to stop this agent
	dockerSocket    = "/var/run/docker.sock"
)

// Service is the agent's side: it prepares an update, and after one tells how it ended.
type Service struct {
	API     API
	Scanner *inventory.Scanner
	Dir     string // the agent's state directory
	Log     *slog.Logger
	AnyHold func() bool // a stack is held stopped
	Poll    time.Duration
}

// Register adds agent.update to the long operations. Call it before their recovery.
func (s *Service) Register(e *restore.Executor) {
	e.Register(TypeUpdate, restore.Extension{
		Validate: func(op *agentv1.Operation) error {
			_, err := parseImage(op.GetAgentUpdate().GetImage())
			return err
		},
		Timeout:     func(*agentv1.Operation) time.Duration { return updateTimeout },
		Run:         s.run,
		Finish:      finish,
		Interrupted: s.interrupted,
		Revise:      s.revise,
	})
}

func parseImage(s string) (reference.Named, error) {
	n, err := reference.ParseNormalizedNamed(s)
	if err != nil || reference.IsNameOnly(n) {
		return nil, errors.New("invalid agent image: a name with a tag or digest is needed")
	}
	return n, nil
}

type failure agentv1.AgentUpdateFailure

func (f failure) Error() string { return code(agentv1.AgentUpdateFailure(f)) }

func code(f agentv1.AgentUpdateFailure) string {
	return strings.ToLower(strings.TrimPrefix(f.String(), "AGENT_UPDATE_FAILURE_"))
}

func result(f agentv1.AgentUpdateFailure, imageID string) *agentv1.OperationResult_AgentUpdate {
	return &agentv1.OperationResult_AgentUpdate{AgentUpdate: &agentv1.AgentUpdateResult{Failure: f, ImageId: imageID}}
}

func finish(res *agentv1.OperationResult, err error) {
	f := agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_DOCKER
	var own failure
	switch {
	case err == nil:
		f = agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_NONE
	case errors.Is(err, context.Canceled):
		f = agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_CANCELLED
	case errors.Is(err, context.DeadlineExceeded):
		f = agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_TIMED_OUT
	case errors.As(err, &own):
		f = agentv1.AgentUpdateFailure(own)
	}
	res.TypedResult = result(f, "")
	if err != nil && res.Detail == "" {
		res.Detail = code(f)
	}
}

func (s *Service) run(ctx context.Context, o *restore.Op, op *agentv1.Operation) (*agentv1.OperationResult, error) {
	want, err := parseImage(op.GetAgentUpdate().GetImage())
	if err != nil {
		return nil, failure(agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_IMAGE)
	}
	if s.AnyHold != nil && s.AnyHold() {
		return nil, failure(agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_STACK_HELD)
	}
	scan, err := s.Scanner.Scan(ctx)
	if err != nil {
		return nil, err
	}
	if scan.Own == nil || scan.Own.Inspect.Config == nil || scan.Own.Inspect.HostConfig == nil {
		return nil, failure(agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_OWN_CONTAINER)
	}
	old := scan.Own.Inspect
	have, err := reference.ParseNormalizedNamed(old.Config.Image)
	if err != nil || have.Name() != want.Name() {
		return nil, failure(agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_OTHER_REPOSITORY)
	}
	o.Progress("image", -1)
	ref := reference.FamiliarString(want)
	imageID, err := s.image(ctx, ref)
	if err != nil {
		return nil, err
	}
	if imageID == old.Image {
		return nil, failure(agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_SAME_IMAGE)
	}
	r := &record{OperationID: o.ID(), Phase: phasePrepared, Name: strings.TrimPrefix(old.Name, "/"),
		OldID: old.ID, Image: ref, ImageID: imageID, Restart: old.HostConfig.RestartPolicy}
	// Both are built before anything changes: an agent that cannot be copied is found here.
	img, err := s.API.ImageInspect(ctx, old.Image)
	if err != nil {
		return nil, err
	}
	if _, err := successor(old, img.InspectResponse, r); err != nil {
		return nil, failure(agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_OWN_CONTAINER)
	}
	opts, err := updaterOptions(old, dockerSocket, s.Dir, o.ID())
	if err != nil {
		return nil, failure(agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_OWN_CONTAINER)
	}
	s.sweep(ctx, "", "") // one that an earlier update could not remove
	if err := save(s.Dir, recordFile, r); err != nil {
		return nil, failure(agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_STATE)
	}
	o.Progress("replace", -1)
	created, err := s.API.ContainerCreate(ctx, opts)
	if err != nil {
		return nil, err
	}
	if _, err := s.API.ContainerStart(ctx, created.ID, client.ContainerStartOptions{}); err != nil {
		s.sweep(context.WithoutCancel(ctx), r.OperationID, "")
		return nil, err
	}
	// From here the updater decides: it stops this agent, which leaves the operation open.
	poll := s.Poll
	if poll == 0 {
		poll = 200 * time.Millisecond
	}
	for start := time.Now(); !o.Stopping(); {
		time.Sleep(poll)
		now, err := loadRecord(s.Dir)
		if err == nil && now != nil && now.OperationID == r.OperationID && now.Phase == phaseUndone {
			// It failed before it could stop this agent.
			s.sweep(context.WithoutCancel(ctx), r.OperationID, "")
			return nil, failure(failureOf(now))
		}
		if time.Since(start) > handoverTimeout {
			s.Recover(context.WithoutCancel(ctx)) // the updater does not work: as after a restart
			return nil, failure(agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_NOT_STARTED)
		}
	}
	return nil, restore.ErrLeftOpen
}

// image downloads ref; an image that is only on the node (never in a registry) is taken as is.
func (s *Service) image(ctx context.Context, ref string) (string, error) {
	pull := func() error {
		resp, err := s.API.ImagePull(ctx, ref, client.ImagePullOptions{})
		if err != nil {
			return err
		}
		defer resp.Close()
		return resp.Wait(ctx)
	}
	err := pull()
	if ctx.Err() != nil {
		return "", ctx.Err()
	}
	img, ierr := s.API.ImageInspect(ctx, ref)
	if ierr != nil {
		if err != nil || cerrdefs.IsNotFound(ierr) {
			return "", failure(agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_IMAGE)
		}
		return "", ierr
	}
	return img.ID, nil
}

func failureOf(r *record) agentv1.AgentUpdateFailure {
	switch r.Failure {
	case failNotStarted:
		return agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_NOT_STARTED
	case failNotConnected:
		return agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_NOT_CONNECTED
	}
	return agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_INTERRUPTED
}

// interrupted ends the operation in the agent that is left: the new one, or the old one again.
func (s *Service) interrupted(res *agentv1.OperationResult) {
	r, own := s.left()
	outcome(r, own, res)
}

// revise: the new agent stored its success at its start, but did not connect and the old one
// is back.
func (s *Service) revise(res *agentv1.OperationResult) bool {
	r, own := s.left()
	return revise(r, own, res)
}

// left returns the last update's record (nil: none or not readable) and this container's id.
func (s *Service) left() (*record, string) {
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	r, err := loadRecord(s.Dir)
	if err != nil {
		r = nil
	}
	return r, s.own(ctx)
}

func outcome(r *record, own string, res *agentv1.OperationResult) {
	f, image := agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_INTERRUPTED, ""
	if r != nil && r.OperationID == res.GetOperationId() {
		if r.NewID != "" && own == r.NewID {
			f, image = agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_NONE, r.ImageID
			res.Outcome = agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED
			res.Detail = ""
		} else {
			f = failureOf(r)
		}
	}
	res.TypedResult = result(f, image)
	if f != agentv1.AgentUpdateFailure_AGENT_UPDATE_FAILURE_NONE {
		res.Detail = code(f)
	}
}

func revise(r *record, own string, res *agentv1.OperationResult) bool {
	if res.GetOutcome() != agentv1.OperationOutcome_OPERATION_OUTCOME_SUCCEEDED || r == nil ||
		r.OperationID != res.GetOperationId() || own == "" || own != r.OldID {
		return false
	}
	res.Outcome = agentv1.OperationOutcome_OPERATION_OUTCOME_FAILED
	outcome(r, own, res)
	return true
}

func (s *Service) own(ctx context.Context) string {
	scan, err := s.Scanner.Scan(ctx)
	if err != nil || scan.Own == nil {
		return ""
	}
	return scan.Own.Inspect.ID
}

// Recover is called at start, before the journal's recovery. An old agent that runs has
// nothing left to be replaced by: whatever the updater was doing, it stops here.
func (s *Service) Recover(ctx context.Context) {
	r, err := loadRecord(s.Dir)
	if err != nil {
		s.Log.Warn("update record not readable", "error", err.Error())
		return
	}
	if r == nil {
		return
	}
	switch own := s.own(ctx); {
	case own == "":
		s.Log.Warn("own container not found: an update that was running is left alone")
	case own == r.OldID:
		s.sweep(ctx, r.OperationID, "")
		if r.Phase != phaseUndone {
			u := &Updater{API: s.API, Dir: s.Dir, Log: s.Log}
			u.defaults()
			bctx, cancel := context.WithTimeout(ctx, 30*time.Second)
			defer cancel()
			u.back(bctx, r)
		}
	case r.Phase == phaseDone:
		s.sweep(ctx, r.OperationID, r.OldID)
	}
}

// Welcomed is called each time the central accepts this agent: the proof the updater waits for.
func (s *Service) Welcomed() {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Minute)
	defer cancel()
	r, err := loadRecord(s.Dir)
	if err != nil || r == nil || r.Phase != phaseReplaced {
		return
	}
	own := s.own(ctx)
	for own == "" && ctx.Err() == nil { // the Engine did not answer: without the proof the old agent returns
		wait(ctx, time.Second)
		own = s.own(ctx)
	}
	if own != r.NewID {
		return
	}
	if err := save(s.Dir, proofFile, &proof{OperationID: r.OperationID, ContainerID: r.NewID}); err != nil {
		s.Log.Error("the update cannot be confirmed: the previous agent will come back", "error", err.Error())
		return
	}
	// The updater removes the old agent and ends; then its container goes.
	for ctx.Err() == nil {
		wait(ctx, time.Second)
		if r, err := loadRecord(s.Dir); err == nil && r != nil && r.Phase == phaseDone {
			if _, err := s.API.ContainerInspect(ctx, r.OldID, client.ContainerInspectOptions{}); cerrdefs.IsNotFound(err) {
				s.sweep(ctx, r.OperationID, "")
				return
			}
		}
	}
}

// sweep removes the updater of an update (opID "": of any), and the replaced agent when its
// id is given.
func (s *Service) sweep(ctx context.Context, opID, oldID string) {
	ids, err := labelled(ctx, s.API, "service", opID)
	if err != nil {
		s.Log.Warn("updater containers not listed", "error_class", errClass(err))
	}
	if oldID != "" {
		ids = append(ids, oldID)
	}
	for _, id := range ids {
		if _, err := s.API.ContainerRemove(ctx, id, client.ContainerRemoveOptions{Force: true}); err != nil && !cerrdefs.IsNotFound(err) {
			s.Log.Warn("leftover of an update not removed", "error_class", errClass(err))
		}
	}
}

// labelled lists the containers of an update with a component label; opID "" is any update.
func labelled(ctx context.Context, api API, component, opID string) ([]string, error) {
	list, err := api.ContainerList(ctx, client.ContainerListOptions{All: true})
	if err != nil {
		return nil, err
	}
	var out []string
	for _, c := range list.Items {
		id := c.Labels[LabelUpdate]
		if c.Labels[svc.LabelFerryway] == component && id != "" && (opID == "" || id == opID) {
			out = append(out, c.ID)
		}
	}
	slices.Sort(out)
	return out, nil
}

// HelperMain is the updater's entry point.
func HelperMain(ctx context.Context, api API, dir string) int {
	u := &Updater{API: api, Dir: dir, Log: slog.New(slog.NewJSONHandler(os.Stdout, nil))}
	if err := u.Run(ctx); err != nil {
		u.Log.Error("not finished", "error", err.Error())
		return 1
	}
	// The restart policy would start this container again: the agent that is left removes it.
	<-ctx.Done()
	return 0
}
