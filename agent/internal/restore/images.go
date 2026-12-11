package restore

import (
	"context"
	"slices"
	"strings"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/distribution/reference"
	"github.com/moby/moby/client"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

func validateImagesCheck(op *agentv1.Operation) error {
	p := op.GetRestoreImagesCheck()
	if p == nil {
		return invalid("restore.images.check parameters missing")
	}
	if err := validRepository(p.GetRepository()); err != nil {
		return err
	}
	if !snapshotPattern.MatchString(p.GetMetaSnapshotId()) {
		return invalid("invalid snapshot id")
	}
	return nil
}

func imagesTimeout(op *agentv1.Operation) time.Duration {
	return bounded(op.GetRestoreImagesCheck().GetTimeoutS(), defaultImageTimeout, maxImageTimeout)
}

// runImagesCheck checks the images of the definition stored in the copy (never a
// reference chosen by the central): present on the node, else pulled (pull=true) or
// asked to the registry. The Engine API carries no registry credentials, so an image of
// a private registry, like a locally built one, must already be on the node.
func runImagesCheck(ctx context.Context, e *Executor, r *run, op *agentv1.Operation) (*agentv1.OperationResult, error) {
	p := op.GetRestoreImagesCheck()
	res := &agentv1.RestoreImagesCheckResult{}
	out := &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_RestoreImagesCheck{RestoreImagesCheck: res}}
	r.progress("definition", -1)
	scan, err := e.Scanner.Scan(ctx)
	if err != nil {
		return out, err
	}
	bd, err := e.fetchBundle(ctx, r, scan.Own, p.GetRepository(), p.GetMetaSnapshotId())
	if err != nil {
		return out, err
	}
	if bd.Docker == nil || len(bd.Docker.Containers) == 0 {
		return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_DEFINITION_MISSING, "docker description")
	}
	r.progress("images", -1)
	res.Images = e.checkImages(ctx, bd.Docker, p.GetPull())
	var missing []string
	for _, im := range res.Images {
		if im.State == agentv1.RestoreImageState_RESTORE_IMAGE_STATE_UNAVAILABLE {
			missing = append(missing, im.Reference)
		}
	}
	if len(missing) > 0 {
		return out, fail(agentv1.RestoreFailure_RESTORE_FAILURE_IMAGE_UNAVAILABLE, strings.Join(missing, ", "))
	}
	return out, nil
}

// checkImages reports each image of the description.
func (e *Executor) checkImages(ctx context.Context, d *Description, pull bool) []*agentv1.RestoreImageStatus {
	refs, users := d.images()
	var out []*agentv1.RestoreImageStatus
	for _, ref := range refs {
		st := &agentv1.RestoreImageStatus{Reference: ref, Containers: users[ref]}
		out = append(out, st)
		if im, err := e.API.ImageInspect(ctx, ref); err == nil {
			st.State = agentv1.RestoreImageState_RESTORE_IMAGE_STATE_PRESENT
			st.DiffersFromCopy = im.ID != "" && slices.ContainsFunc(d.Containers, func(c DescContainer) bool {
				return (c.Config.Image == ref || c.Config.Image == "" && c.Image == ref) &&
					strings.HasPrefix(c.Image, "sha256:") && c.Image != im.ID
			})
			continue
		} else if !cerrdefs.IsNotFound(err) {
			st.State, st.Reason = agentv1.RestoreImageState_RESTORE_IMAGE_STATE_UNAVAILABLE, "error"
			continue
		}
		named, err := reference.ParseNormalizedNamed(ref)
		if err != nil || strings.HasPrefix(ref, "sha256:") {
			// An image known only by its ID (built or committed locally): never pullable.
			st.State, st.Reason = agentv1.RestoreImageState_RESTORE_IMAGE_STATE_UNAVAILABLE, "not_found"
			continue
		}
		canonical := reference.TagNameOnly(named).String()
		if pull {
			err = e.pull(ctx, canonical)
			if err == nil {
				// The pull stream can end without the image (an error inside the stream).
				if _, err = e.API.ImageInspect(ctx, canonical); err == nil {
					st.State = agentv1.RestoreImageState_RESTORE_IMAGE_STATE_PULLED
					continue
				}
			}
		} else {
			_, err = e.API.DistributionInspect(ctx, canonical, client.DistributionInspectOptions{})
			if err == nil {
				st.State = agentv1.RestoreImageState_RESTORE_IMAGE_STATE_PULLABLE
				continue
			}
		}
		st.State, st.Reason = agentv1.RestoreImageState_RESTORE_IMAGE_STATE_UNAVAILABLE, pullReason(err)
	}
	return out
}

func (e *Executor) pull(ctx context.Context, ref string) error {
	resp, err := e.API.ImagePull(ctx, ref, client.ImagePullOptions{})
	if err != nil {
		return err
	}
	defer resp.Close()
	return resp.Wait(ctx)
}

// pullReason classifies a registry error without quoting it.
func pullReason(err error) string {
	switch {
	case cerrdefs.IsNotFound(err):
		return "not_found"
	case cerrdefs.IsUnauthorized(err), cerrdefs.IsPermissionDenied(err):
		return "unauthorized"
	case cerrdefs.IsUnavailable(err), cerrdefs.IsDeadlineExceeded(err):
		return "unreachable"
	}
	msg := strings.ToLower(err.Error())
	switch {
	case strings.Contains(msg, "not found") || strings.Contains(msg, "manifest unknown"):
		return "not_found"
	case strings.Contains(msg, "unauthorized") || strings.Contains(msg, "denied"):
		return "unauthorized"
	case strings.Contains(msg, "dial") || strings.Contains(msg, "timeout") || strings.Contains(msg, "no such host"):
		return "unreachable"
	}
	return "error"
}
