package migration

import (
	"bufio"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"regexp"
	"slices"
	"strings"
	"time"

	cerrdefs "github.com/containerd/errdefs"
	"github.com/distribution/reference"
	"github.com/moby/moby/client"
	ocispec "github.com/opencontainers/image-spec/specs-go/v1"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/restore"
)

// image.export (old node) and image.import (arrival node), agent design points 15 and 16,
// spikes/phase2 M4. The export saves by reference ("GET /images/{name}/get" with the node
// platform, API 1.48: a save by ID drops the names, Engine API reference v1.48), one restic
// snapshot per image (/images/<id hex>.tar, tags fw-stack, fw-op, fw-kind=image). The import
// reads the tar twice from the repository: pass 1 checks size, sha256 and the names it would
// apply; pass 2 streams it into "POST /images/load?quiet=1&platform=", whose errors come as
// errorDetail lines after HTTP 200 (M4), so every line is parsed. A reference that already
// names the tar's image on the arrival node (TarScan.ImageIDs) is no clash: nothing is moved,
// and with every reference in that state nothing is loaded (a repeat after a lost result, an
// agent killed after the load, an image another stack of that node already uses).

var (
	uuidPattern    = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$`)
	imageIDPattern = regexp.MustCompile(`^(sha256:)?[0-9a-f]{64}$`)
	sha256Pattern  = regexp.MustCompile(`^[0-9a-f]{64}$`)
)

// After a cancel the Engine gets this long to end a load whose tar was complete (layers still
// being written); when the agent stops, what fits its shutdown budget.
const (
	loadGrace         = 60 * time.Second
	loadGraceStopping = 2 * time.Second
)

func parsePlatform(s string) (ocispec.Platform, error) {
	parts := strings.Split(s, "/")
	if len(parts) < 2 || len(parts) > 3 || parts[0] == "" || parts[1] == "" {
		return ocispec.Platform{}, errors.New("platform")
	}
	for _, p := range parts {
		if !restore.ObjectNamePattern.MatchString(p) {
			return ocispec.Platform{}, errors.New("platform")
		}
	}
	p := ocispec.Platform{OS: parts[0], Architecture: parts[1]}
	if len(parts) == 3 {
		p.Variant = parts[2]
	}
	return p, nil
}

func validRef(r string) bool {
	_, err := reference.ParseNormalizedNamed(r)
	return err == nil && len(r) <= 512
}

func validateExport(op *agentv1.Operation) error {
	p := op.GetImageExport()
	if p == nil {
		return invalid("image.export parameters missing")
	}
	if !restore.StackKeyPattern.MatchString(p.GetStackKey()) || !uuidPattern.MatchString(p.GetStackId()) {
		return invalid("invalid stack")
	}
	if err := restore.ValidRepository(p.GetRepository()); err != nil {
		return err
	}
	if len(p.GetReferences()) == 0 || len(p.GetReferences()) > 100 {
		return invalid("references missing or too many")
	}
	for _, r := range p.GetReferences() {
		if !validRef(r) {
			return invalid("invalid image reference")
		}
	}
	if _, err := parsePlatform(p.GetPlatform()); err != nil {
		return invalid("invalid platform")
	}
	return nil
}

func validateImport(op *agentv1.Operation) error {
	p := op.GetImageImport()
	if p == nil {
		return invalid("image.import parameters missing")
	}
	if err := restore.ValidRepository(p.GetRepository()); err != nil {
		return err
	}
	if len(p.GetImages()) == 0 || len(p.GetImages()) > 100 {
		return invalid("images missing or too many")
	}
	for _, im := range p.GetImages() {
		if !restore.SnapshotPattern.MatchString(im.GetSnapshotId()) || !imageIDPattern.MatchString(im.GetSourceImageId()) {
			return invalid("invalid snapshot or image id")
		}
		if len(im.GetReferences()) == 0 || len(im.GetReferences()) > 20 || !sha256Pattern.MatchString(im.GetSha256()) || im.GetTarBytes() == 0 {
			return invalid("invalid image item")
		}
		for _, r := range im.GetReferences() {
			if !validRef(r) {
				return invalid("invalid image reference")
			}
		}
	}
	if _, err := parsePlatform(p.GetPlatform()); err != nil {
		return invalid("invalid platform")
	}
	return nil
}

// itemFailure is the code of one image that failed (the operation's end when it was cut).
func itemFailure(ctx context.Context, err error) agentv1.MigrationFailure {
	var fe *failErr
	switch {
	case errors.Is(ctx.Err(), context.DeadlineExceeded):
		return agentv1.MigrationFailure_MIGRATION_FAILURE_TIMED_OUT
	case ctx.Err() != nil:
		return agentv1.MigrationFailure_MIGRATION_FAILURE_CANCELLED
	case errors.As(err, &fe):
		return fe.code
	}
	return agentv1.MigrationFailure_MIGRATION_FAILURE_DOCKER
}

// tarName is the file of an image in its snapshot: /images/<id hex>.tar.
func tarName(imageID string) string {
	return "/images/" + strings.TrimPrefix(imageID, "sha256:") + ".tar"
}

// ---------------------------------------------------------------- export

func runExport(ctx context.Context, o *Ops, op *restore.Op, p *agentv1.Operation) (*agentv1.OperationResult, error) {
	params := p.GetImageExport()
	res := &agentv1.ImageExportResult{}
	out := &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_ImageExport{ImageExport: res}}
	platform, _ := parsePlatform(params.GetPlatform())
	scan, err := o.Scanner.Scan(ctx)
	if err != nil {
		return out, dockerFail("scan", err)
	}
	st := stackFor(scan, params.GetStackKey())
	if st == nil {
		return out, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_STACK_UNKNOWN, params.GetStackKey())
	}
	// Only Config.Image references of the stack's containers (names from the inventory).
	runs := map[string][]string{} // reference -> image ids its containers run
	for _, c := range st.Containers {
		if c.Inspect.Config != nil {
			runs[c.Inspect.Config.Image] = append(runs[c.Inspect.Config.Image], c.Inspect.Image)
		}
	}
	for _, r := range params.GetReferences() {
		if _, ok := runs[r]; !ok {
			return out, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_NOT_IN_STACK, r)
		}
	}
	repo, err := o.R.HelperRepo(params.GetRepository())
	if err != nil {
		return out, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_REPOSITORY, "no_identity")
	}
	node := ""
	if o.NodeID != nil {
		node = o.NodeID()
	}
	if node == "" {
		return out, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_REPOSITORY, "node_id")
	}
	var firstFail error
	for i, ref := range params.GetReferences() {
		op.Progress(fmt.Sprintf("export %d/%d", i+1, len(params.GetReferences())), -1)
		ex, err := o.exportOne(ctx, op, ref, runs[ref], platform, repo, node, params.GetStackId())
		res.Images = append(res.Images, ex) // also when cancelled: a snapshot written is reported
		if ctx.Err() != nil {
			return out, ctx.Err()
		}
		if err != nil {
			op.Logf(agentv1.LogLevel_LOG_LEVEL_ERROR, "export of %s failed: %s", ref, err.Error())
			if firstFail == nil {
				firstFail = err
			}
			continue
		}
		op.Logf(agentv1.LogLevel_LOG_LEVEL_INFO, "exported %s: %d bytes, snapshot %s", ref, ex.GetTarBytes(), ex.GetSnapshotId()[:12])
	}
	return out, firstFail
}

func (o *Ops) exportOne(ctx context.Context, op *restore.Op, ref string, runs []string, platform ocispec.Platform,
	repo *restore.HelperRepo, node, stackID string) (*agentv1.ImageExported, error) {
	ex := &agentv1.ImageExported{Reference: ref}
	setFail := func(err error) (*agentv1.ImageExported, error) {
		ex.Failure = itemFailure(ctx, err)
		return ex, err
	}
	im, err := o.API.ImageInspect(ctx, ref)
	if cerrdefs.IsNotFound(err) {
		return setFail(fail(agentv1.MigrationFailure_MIGRATION_FAILURE_IMAGE_MISSING, ref))
	}
	if err != nil {
		return setFail(dockerFail("image_inspect", err))
	}
	ex.ImageId = im.InspectResponse.ID
	// The tar of "name@sha256:..." carries no name, and a load gives that reference to nothing
	// (28.0.4 and 29.10.0, both directions): the arrival node could not create the stack from it.
	if n, err := reference.ParseNormalizedNamed(ref); err == nil {
		if _, byDigest := n.(reference.Digested); byDigest {
			return setFail(fail(agentv1.MigrationFailure_MIGRATION_FAILURE_BY_DIGEST, ref))
		}
	}
	// The reference must still name the image the containers run (M4: a rebuilt tag would
	// carry the newer build; on Engine 29 the old one cannot be exported by ID).
	for _, id := range runs {
		if id != ex.GetImageId() {
			return setFail(fail(agentv1.MigrationFailure_MIGRATION_FAILURE_IMAGE_CHANGED_LOCALLY, ref))
		}
	}
	save, err := o.API.ImageSave(ctx, []string{ref}, client.ImageSaveWithPlatforms(platform))
	if err != nil {
		return setFail(fail(agentv1.MigrationFailure_MIGRATION_FAILURE_STREAM, "save: "+errClass(err)))
	}
	defer save.Close()
	pr, pw := io.Pipe()
	var trailer Trailer
	streamOK := false
	fed := make(chan struct{})
	go func() {
		defer close(fed)
		fw := newFrameWriter(pw)
		_, err := io.Copy(fw, save)
		streamOK = err == nil
		trailer, _ = fw.Close(streamOK)
		_ = pw.Close()
	}()
	tags := []string{"fw-stack=" + stackID, "fw-op=" + op.ID(), "fw-kind=image"}
	spec := &svcSpec{opID: op.ID(), network: netAgent, stdin: pr,
		req: &Request{Action: ActionExport, Repo: repo, Host: node, Tags: tags, Filename: tarName(ex.GetImageId())}}
	hr, err := o.runHelper(ctx, op, spec)
	_ = save.Close()
	_ = pr.CloseWithError(errors.New("helper ended"))
	<-fed
	if err != nil {
		return setFail(err)
	}
	o.logRestic(op, hr)
	// The helper knows which side failed. The feed (streamOK) breaks in both cases: when restic
	// ends early nobody reads the rest of the stream.
	switch {
	case hr.Error == "" && streamOK:
	case hr.Error == HErrRepository:
		return setFail(fail(agentv1.MigrationFailure_MIGRATION_FAILURE_REPOSITORY, hr.What))
	case hr.Error == "" || hr.Error == HErrStream:
		return setFail(fail(agentv1.MigrationFailure_MIGRATION_FAILURE_STREAM, ref))
	default:
		return setFail(fail(agentv1.MigrationFailure_MIGRATION_FAILURE_RESTIC, hr.What))
	}
	ex.TarBytes, ex.Sha256, ex.SnapshotId, ex.DataAdded = trailer.Bytes, trailer.SHA256, hr.Snapshot, hr.DataAdded
	ex.Failure = agentv1.MigrationFailure_MIGRATION_FAILURE_NONE
	return ex, nil
}

// logRestic writes restic's fatal messages (no secrets) to the agent's log.
func (o *Ops) logRestic(op *restore.Op, hr *HelperResult) {
	for _, m := range hr.ResticErrors {
		o.log().Warn("restic error", "operation_id", op.ID(), "message", m[:min(len(m), maxDetailLen)])
	}
}

// ---------------------------------------------------------------- import

func runImport(ctx context.Context, o *Ops, op *restore.Op, p *agentv1.Operation) (*agentv1.OperationResult, error) {
	params := p.GetImageImport()
	res := &agentv1.ImageImportResult{}
	out := &agentv1.OperationResult{TypedResult: &agentv1.OperationResult_ImageImport{ImageImport: res}}
	platform, _ := parsePlatform(params.GetPlatform())
	repo, err := o.R.HelperRepo(params.GetRepository())
	if err != nil {
		return out, fail(agentv1.MigrationFailure_MIGRATION_FAILURE_REPOSITORY, "no_identity")
	}
	var firstFail error
	for i, it := range params.GetImages() {
		op.Progress(fmt.Sprintf("import %d/%d", i+1, len(params.GetImages())), -1)
		im, err := o.importOne(ctx, op, it, platform, repo)
		res.Images = append(res.Images, im) // also when cancelled: an image loaded is reported
		if ctx.Err() != nil {
			return out, ctx.Err()
		}
		if err != nil {
			op.Logf(agentv1.LogLevel_LOG_LEVEL_ERROR, "import of snapshot %s failed: %s", it.GetSnapshotId()[:12], err.Error())
			if firstFail == nil {
				firstFail = err
			}
			continue
		}
		op.Logf(agentv1.LogLevel_LOG_LEVEL_INFO, "imported %s", strings.Join(it.GetReferences(), ", "))
	}
	return out, firstFail
}

func (o *Ops) importOne(ctx context.Context, op *restore.Op, it *agentv1.ImageImportItem, platform ocispec.Platform,
	repo *restore.HelperRepo) (*agentv1.ImageImported, error) {
	im := &agentv1.ImageImported{SnapshotId: it.GetSnapshotId(), References: slices.Clone(it.GetReferences())}
	setFail := func(err error) (*agentv1.ImageImported, error) {
		im.Failure = itemFailure(ctx, err)
		return im, err
	}
	file := tarName(it.GetSourceImageId())
	helperFail := func(hr *HelperResult) error {
		o.logRestic(op, hr)
		switch hr.Error {
		case HErrRepository:
			return fail(agentv1.MigrationFailure_MIGRATION_FAILURE_REPOSITORY, hr.What)
		case HErrNotFound, HErrTar:
			return fail(agentv1.MigrationFailure_MIGRATION_FAILURE_IMAGE_CORRUPT, it.GetSnapshotId()[:12])
		}
		return fail(agentv1.MigrationFailure_MIGRATION_FAILURE_RESTIC, hr.What)
	}

	// Pass 1: size, sha256, and every name the load would apply.
	hr, err := o.runHelper(ctx, op, &svcSpec{opID: op.ID(), network: netAgent,
		req: &Request{Action: ActionScan, Repo: repo, Snapshot: it.GetSnapshotId(), Filename: file}})
	if err != nil {
		return setFail(err)
	}
	if hr.Error != "" {
		return setFail(helperFail(hr))
	}
	if hr.Bytes != it.GetTarBytes() || hr.SHA256 != it.GetSha256() {
		return setFail(fail(agentv1.MigrationFailure_MIGRATION_FAILURE_IMAGE_CORRUPT, it.GetSnapshotId()[:12]))
	}
	expected := map[string]bool{}
	for _, r := range it.GetReferences() {
		expected[normalizeRef(r)] = true
	}
	for _, n := range hr.Names {
		if !expected[n] {
			return setFail(fail(agentv1.MigrationFailure_MIGRATION_FAILURE_UNEXPECTED_TAG, strings.TrimPrefix(n, "!")))
		}
	}
	for _, r := range it.GetReferences() {
		if !slices.Contains(hr.Names, normalizeRef(r)) { // the load would leave an untagged image
			return setFail(fail(agentv1.MigrationFailure_MIGRATION_FAILURE_IMAGE_CORRUPT, "not_named: "+r))
		}
	}

	// Tags already on this node: never moved when a container uses them, else only when the
	// user accepted it (replace_tag).
	containers, err := o.allContainers(ctx)
	if err != nil {
		return setFail(err)
	}
	present := map[string]bool{}
	same := 0
	for _, r := range it.GetReferences() {
		cur, err := o.API.ImageInspect(ctx, r)
		if cerrdefs.IsNotFound(err) {
			continue
		}
		if err != nil {
			return setFail(dockerFail("image_inspect", err))
		}
		present[r] = true
		if slices.Contains(hr.ImageIDs, cur.InspectResponse.ID) {
			same++
			im.ImageId = cur.InspectResponse.ID
			continue
		}
		for _, c := range containers {
			if c.Config != nil && normalizeRef(c.Config.Image) == normalizeRef(r) {
				return setFail(fail(agentv1.MigrationFailure_MIGRATION_FAILURE_TAG_IN_USE, r+" by "+ctrName(c)))
			}
		}
		if !it.GetReplaceTag() {
			return setFail(fail(agentv1.MigrationFailure_MIGRATION_FAILURE_TAG_EXISTS, r))
		}
	}

	if same == len(it.GetReferences()) {
		op.Logf(agentv1.LogLevel_LOG_LEVEL_INFO, "%s: this image is already on the node, not loaded again", strings.Join(it.GetReferences(), ", "))
		im.Loaded, im.Failure = true, agentv1.MigrationFailure_MIGRATION_FAILURE_NONE
		return im, nil
	}

	// Pass 2: the tar again, into the Engine's load; counted and hashed on the way. On a cancel
	// the helper's stream ends first, so the Engine ends the load by itself (a cut tar applies
	// no name); only past the grace is the call itself cut.
	lctx, cutLoad := context.WithCancel(context.WithoutCancel(ctx))
	defer cutLoad()
	defer context.AfterFunc(ctx, func() {
		grace := loadGrace
		if op.Stopping() {
			grace = loadGraceStopping
		}
		time.AfterFunc(o.stopGrace(op)+grace, cutLoad)
	})()
	var loadErr error
	var n uint64
	h := sha256.New()
	hr, err = o.runHelper(ctx, op, &svcSpec{opID: op.ID(), network: netAgent,
		req: &Request{Action: ActionDump, Repo: repo, Snapshot: it.GetSnapshotId(), Filename: file},
		rawStdout: func(r io.Reader) error {
			// One goroutine reads the tar, counts and hashes it, and feeds the load through a
			// pipe; whatever the Engine does not read is still counted (never two readers).
			pr, pw := io.Pipe()
			fed := make(chan struct{})
			go func() {
				defer close(fed)
				cr := &countingReader{r: r, h: h}
				_, err := io.Copy(pw, cr)
				_ = pw.CloseWithError(err)
				_, _ = io.Copy(io.Discard, cr)
				n = cr.n
			}()
			defer func() { _ = pr.CloseWithError(errors.New("load ended")); <-fed }()
			lr, err := o.API.ImageLoad(lctx, pr, client.ImageLoadWithQuiet(true), client.ImageLoadWithPlatforms(platform))
			if err != nil {
				loadErr = fail(agentv1.MigrationFailure_MIGRATION_FAILURE_LOAD, errClass(err))
				return loadErr
			}
			defer lr.Close()
			loadErr = loadStreamError(lr)
			return loadErr
		}})
	created := func() []string {
		var out []string
		for _, r := range it.GetReferences() {
			if !present[r] {
				out = append(out, r)
			}
		}
		return out
	}
	if err != nil {
		// Cancelled (or the helper is gone) after the whole tar went in: the load may have
		// finished. An image the central does not know of is not left behind.
		o.untag(ctx, op, created())
		return setFail(err)
	}
	corrupt := n != it.GetTarBytes() || hex.EncodeToString(h.Sum(nil)) != it.GetSha256()
	switch {
	case hr.Error != "":
		o.untag(ctx, op, created())
		return setFail(helperFail(hr))
	case loadErr != nil:
		o.untag(ctx, op, created())
		return setFail(loadErr)
	case corrupt:
		o.untag(ctx, op, created())
		return setFail(fail(agentv1.MigrationFailure_MIGRATION_FAILURE_IMAGE_CORRUPT, it.GetSnapshotId()[:12]))
	}
	for _, r := range it.GetReferences() {
		got, err := o.API.ImageInspect(lctx, r)
		if err != nil {
			return setFail(fail(agentv1.MigrationFailure_MIGRATION_FAILURE_LOAD, "not_tagged: "+r))
		}
		im.ImageId = got.InspectResponse.ID
	}
	im.Loaded, im.Failure = true, agentv1.MigrationFailure_MIGRATION_FAILURE_NONE
	return im, nil
}

// loadStreamError reads every JSON line of a load answer: an error or errorDetail fails the
// load even after HTTP 200 (M4). The Engine's text is never returned.
func loadStreamError(r io.Reader) error {
	sc := bufio.NewScanner(r)
	sc.Buffer(make([]byte, 64<<10), 1<<20)
	for sc.Scan() {
		var m struct {
			Error       string          `json:"error"`
			ErrorDetail json.RawMessage `json:"errorDetail"`
		}
		if json.Unmarshal(sc.Bytes(), &m) != nil {
			continue
		}
		if m.Error != "" || len(m.ErrorDetail) > 0 && string(m.ErrorDetail) != "null" {
			return fail(agentv1.MigrationFailure_MIGRATION_FAILURE_LOAD, "engine")
		}
	}
	if err := sc.Err(); err != nil {
		return fail(agentv1.MigrationFailure_MIGRATION_FAILURE_LOAD, "answer")
	}
	return nil
}

// untag removes the references a failed import created (never one that was there before).
func (o *Ops) untag(ctx context.Context, op *restore.Op, refs []string) {
	for _, r := range refs {
		if _, err := o.API.ImageRemove(context.WithoutCancel(ctx), r, client.ImageRemoveOptions{}); err != nil && !cerrdefs.IsNotFound(err) {
			op.Logf(agentv1.LogLevel_LOG_LEVEL_WARN, "could not remove the tag %s after a failed import", r)
		}
	}
}
