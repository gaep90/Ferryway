package selfupdate

import (
	"context"
	"errors"
	"log/slog"
	"strings"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/moby/moby/api/types/container"
	"github.com/moby/moby/client"
)

// API is the Docker client subset used here.
type API interface {
	ContainerList(ctx context.Context, options client.ContainerListOptions) (client.ContainerListResult, error)
	ContainerInspect(ctx context.Context, id string, options client.ContainerInspectOptions) (client.ContainerInspectResult, error)
	ContainerCreate(ctx context.Context, options client.ContainerCreateOptions) (client.ContainerCreateResult, error)
	ContainerStart(ctx context.Context, id string, options client.ContainerStartOptions) (client.ContainerStartResult, error)
	ContainerStop(ctx context.Context, id string, options client.ContainerStopOptions) (client.ContainerStopResult, error)
	ContainerRename(ctx context.Context, id string, options client.ContainerRenameOptions) (client.ContainerRenameResult, error)
	ContainerUpdate(ctx context.Context, id string, options client.ContainerUpdateOptions) (client.ContainerUpdateResult, error)
	ContainerRemove(ctx context.Context, id string, options client.ContainerRemoveOptions) (client.ContainerRemoveResult, error)
	ImageInspect(ctx context.Context, id string, opts ...client.ImageInspectOption) (client.ImageInspectResult, error)
	ImagePull(ctx context.Context, ref string, options client.ImagePullOptions) (client.ImagePullResponse, error)
}

// Updater does the replacement, in its own container.
type Updater struct {
	API   API
	Dir   string
	Log   *slog.Logger
	Proof time.Duration // how long the new agent has to reach the central (3 min)
	Poll  time.Duration // 1 s
	Retry time.Duration // between two tries of a step that must not be given up (5 s)
}

func (u *Updater) defaults() {
	if u.Proof == 0 {
		u.Proof = 3 * time.Minute
	}
	if u.Poll == 0 {
		u.Poll = time.Second
	}
	if u.Retry == 0 {
		u.Retry = 5 * time.Second
	}
}

const oldSuffix = "-previous"

// Run goes on from the record until one agent is left, new or old.
func (u *Updater) Run(ctx context.Context) error {
	u.defaults()
	r, err := loadRecord(u.Dir)
	if err != nil {
		return err
	}
	if r == nil {
		return errors.New("nothing to update")
	}
	if r.Phase == phasePrepared || r.Phase == phaseReplaced {
		if why := u.forward(ctx, r); why != "" {
			if ctx.Err() != nil {
				return ctx.Err() // started again later, from the same point
			}
			u.Log.Warn("the new agent is not good: going back", "reason", why)
			r.Phase, r.Failure = phaseBack, why
			if !u.write(ctx, r) {
				return ctx.Err()
			}
		} else {
			// After this line the update is not undone any more.
			r.Phase = phaseDone
			if !u.write(ctx, r) {
				return ctx.Err()
			}
			u.Log.Info("the new agent is connected")
		}
	}
	switch r.Phase {
	case phaseDone:
		u.insist(ctx, "remove the old agent", func() error { return u.remove(ctx, r.OldID) })
	case phaseBack, phaseUndone: // undone: perhaps cut before the old agent was started
		u.back(ctx, r)
	}
	return ctx.Err()
}

// insist repeats a step until it succeeds: giving up would leave the node without an agent.
// It returns false only when ctx ended before that: no later step may run then.
func (u *Updater) insist(ctx context.Context, what string, step func() error) bool {
	for {
		if ctx.Err() != nil {
			return false
		}
		err := step()
		if err == nil {
			return true
		}
		u.Log.Error("trying again", "step", what, "error_class", errClass(err))
		wait(ctx, u.Retry)
	}
}

func (u *Updater) write(ctx context.Context, r *record) bool {
	return u.insist(ctx, "write the state", func() error { return save(u.Dir, recordFile, r) })
}

// forward replaces the old agent and waits for the proof; it returns why it failed, "" if not.
func (u *Updater) forward(ctx context.Context, r *record) string {
	if r.Phase == phasePrepared {
		if err := u.replace(ctx, r); err != nil {
			u.Log.Error("replacement failed", "error_class", errClass(err))
			return failNotStarted
		}
	}
	if _, err := u.API.ContainerStart(ctx, r.NewID, client.ContainerStartOptions{}); err != nil {
		u.Log.Error("the new agent does not start", "error_class", errClass(err))
		return failNotStarted
	}
	deadline := time.Now().Add(u.Proof) // again in full after a cut: the node may have restarted
	for {
		p := &proof{}
		if ok, err := load(u.Dir, proofFile, p); err == nil && ok && p.OperationID == r.OperationID && p.ContainerID == r.NewID {
			return ""
		}
		if ctx.Err() != nil || !time.Now().Before(deadline) {
			return failNotConnected
		}
		wait(ctx, u.Poll)
	}
}

func (u *Updater) replace(ctx context.Context, r *record) error {
	insp, err := u.API.ContainerInspect(ctx, r.OldID, client.ContainerInspectOptions{})
	if err != nil {
		return err
	}
	old := insp.Container
	img, err := u.API.ImageInspect(ctx, old.Image)
	if err != nil {
		return err
	}
	opts, err := successor(old, img.InspectResponse, r)
	if err != nil {
		return err
	}
	// Without a policy the stopped container stays stopped, whatever happens to the node.
	if err := u.policy(ctx, r.OldID, container.RestartPolicy{Name: container.RestartPolicyDisabled}); err != nil {
		return err
	}
	if _, err := u.API.ContainerStop(ctx, r.OldID, client.ContainerStopOptions{}); err != nil {
		return err
	}
	if strings.TrimPrefix(old.Name, "/") == r.Name {
		if _, err := u.API.ContainerRename(ctx, r.OldID, client.ContainerRenameOptions{NewName: r.Name + oldSuffix}); err != nil {
			return err
		}
	}
	// A new container made by a run that was cut before it could write its id.
	if err := u.removeNew(ctx, r); err != nil {
		return err
	}
	created, err := u.API.ContainerCreate(ctx, opts)
	if err != nil {
		return err
	}
	r.NewID, r.Phase = created.ID, phaseReplaced
	return save(u.Dir, recordFile, r)
}

// back removes the new agent and starts the old one again; nothing here is given up.
func (u *Updater) back(ctx context.Context, r *record) {
	_ = u.insist(ctx, "remove the new agent", func() error { return u.removeNew(ctx, r) }) &&
		u.insist(ctx, "rename the old agent", func() error {
			insp, err := u.API.ContainerInspect(ctx, r.OldID, client.ContainerInspectOptions{})
			if err != nil || strings.TrimPrefix(insp.Container.Name, "/") == r.Name {
				return err
			}
			_, err = u.API.ContainerRename(ctx, r.OldID, client.ContainerRenameOptions{NewName: r.Name})
			return err
		}) &&
		u.insist(ctx, "restart policy of the old agent", func() error { return u.policy(ctx, r.OldID, r.Restart) }) &&
		u.undone(ctx, r) &&
		// Last: the old agent removes this container as soon as it runs.
		u.insist(ctx, "start the old agent", func() error {
			_, err := u.API.ContainerStart(ctx, r.OldID, client.ContainerStartOptions{})
			return err
		})
}

func (u *Updater) undone(ctx context.Context, r *record) bool {
	r.Phase = phaseUndone
	return u.write(ctx, r)
}

func (u *Updater) policy(ctx context.Context, id string, p container.RestartPolicy) error {
	_, err := u.API.ContainerUpdate(ctx, id, client.ContainerUpdateOptions{RestartPolicy: &p})
	return err
}

// removeNew removes the containers labelled as the new agent of this update, never the old one.
func (u *Updater) removeNew(ctx context.Context, r *record) error {
	ids, err := labelled(ctx, u.API, "agent", r.OperationID)
	if err != nil {
		return err
	}
	for _, id := range ids {
		if id != r.OldID {
			if err := u.remove(ctx, id); err != nil {
				return err
			}
		}
	}
	return nil
}

// remove keeps the volumes: the state is shared by the two agents.
func (u *Updater) remove(ctx context.Context, id string) error {
	_, err := u.API.ContainerRemove(ctx, id, client.ContainerRemoveOptions{Force: true})
	if cerrdefs.IsNotFound(err) {
		return nil
	}
	return err
}

func wait(ctx context.Context, d time.Duration) {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
	case <-t.C:
	}
}

// errClass names an Engine error without quoting it.
func errClass(err error) string {
	switch {
	case cerrdefs.IsNotFound(err):
		return "not_found"
	case cerrdefs.IsConflict(err):
		return "conflict"
	case cerrdefs.IsInvalidArgument(err):
		return "invalid"
	case errors.Is(err, context.Canceled), errors.Is(err, context.DeadlineExceeded):
		return "cut"
	}
	return "docker"
}
