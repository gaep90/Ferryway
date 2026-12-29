// Package channel keeps the agent's WebSocket channel to the central open:
// Hello/Welcome handshake, Resync, heartbeats, certificate renewal and
// reconnection with backoff. One Frame per binary message (proto/ferryway/agent/v1).
//
// WebSocket library: github.com/coder/websocket. Its Conn allows concurrent
// calls except Read; cancelling the context of a Read or Write closes the
// connection (conn.go setupReadTimeout/setupWriteTimeout, v1.8.16), so reads
// use a context that only ends with the session and shutdown goes through Close.
package channel

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"runtime"
	"slices"
	"time"

	"github.com/coder/websocket"

	"ferryway/agent/internal/backoff"
	"ferryway/agent/internal/dockerx"
	"ferryway/agent/internal/enroll"
	"ferryway/agent/internal/protocol"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/state"
	"ferryway/agent/internal/tlsclient"
	"ferryway/agent/internal/version"
)

// MaxFrameSize is the largest frame accepted or sent (4 MiB).
const MaxFrameSize = 4 << 20

// CloseRefused is the close code the central uses after a Refused frame.
const CloseRefused websocket.StatusCode = 4403

// MaxClockSkew is the clock difference with the central that triggers a warning.
const MaxClockSkew = 60 * time.Second

const (
	dialTimeout  = 30 * time.Second
	writeTimeout = 10 * time.Second
	pingTimeout  = 20 * time.Second
)

// HealthSource provides the last Docker health check.
type HealthSource interface {
	Snapshot() dockerx.Health
}

// Operations runs the operations the central sends (ops.Dispatcher).
type Operations interface {
	// Handle processes one Operation frame until its result is sent; called on
	// its own goroutine. ctx ends with the connection; send is safe for concurrent use.
	Handle(ctx context.Context, op *agentv1.Operation, send func(*agentv1.Frame) error)
	// Cancel cancels a running operation.
	Cancel(operationID string)
	// PushInventory sends an unsolicited inventory when a fast-read slot is free.
	PushInventory(ctx context.Context, send func(*agentv1.Frame) error)
}

// LongOperations is the journal side of the long operations (backup.Executor):
// Resync content, log and result acknowledgements, resend after reconnection.
type LongOperations interface {
	// ResyncEntries lists the journal entries the central has not acknowledged.
	ResyncEntries() []*agentv1.JournalEntry
	// Connected gives the send function of a new connection and the central's
	// acknowledged log sequences (Welcome.log_acks); called after Resync.
	Connected(send func(*agentv1.Frame) error, logAcks map[string]uint64)
	// Disconnected is called when the connection ends.
	Disconnected()
	AckResult(operationID string)
	AckLogs(operationID string, seq uint64)
	// CurrentOperation is the running long operation, "" if none (Heartbeat).
	CurrentOperation() string
}

// currentOperation is implemented by Operations that run long operations (stage 10).
type currentOperation interface{ CurrentOperation() string }

// opsLong is implemented by Operations that run journaled operations of their own (stage
// 10 restore and stack operations): acknowledgements and the connection for their logs.
type opsLong interface {
	AckResult(operationID string)
	AckLogs(operationID string, seq uint64)
	Connected(send func(*agentv1.Frame) error, logAcks map[string]uint64)
	Disconnected()
}

// typeLister is implemented by Operations that announce their operation types (phase 2:
// Hello.operation_types, P3).
type typeLister interface{ OperationTypes() []string }

// resyncer is implemented by Operations that report long operations in Resync (stage 10).
type resyncer interface {
	ResyncEntries(send func(*agentv1.Frame) error) []*agentv1.JournalEntry
}

// Options configure the client. Zero timings take the defaults of the design.
type Options struct {
	URL        string // wss URL of the channel
	ServerName string // host the central certificate must match
	Store      *state.Store
	Docker     HealthSource
	NodeName   func() string
	Log        *slog.Logger
	// Ops runs operations; nil refuses every operation as an unknown type.
	Ops Operations
	// Long is the journal of the long operations; nil sends an empty Resync.
	Long LongOperations

	// Welcomed is called, on its own goroutine, each time the central accepts the agent.
	Welcomed func()

	HeartbeatInterval  time.Duration // 30 s
	WelcomeTimeout     time.Duration // 15 s (the central waits 10 s for Hello)
	RenewalRetry       time.Duration // 1 h
	StableAfter        time.Duration // 60 s: backoff reset
	RefusedRetry       time.Duration // 10 min after REVOKED, UNKNOWN_NODE, PROTOCOL_VERSION
	BackoffMin         time.Duration // 1 s
	BackoffMax         time.Duration // 60 s
	InstalledCloseWait time.Duration // 30 s: close ourselves if the central does not after CertificateInstalled
	InventoryInterval  time.Duration // 10 min: unsolicited inventory (also sent after Resync)

	Now    func() time.Time
	Sleep  func(ctx context.Context, d time.Duration) error
	Dialer *net.Dialer
}

func (o *Options) defaults() {
	def := func(p *time.Duration, v time.Duration) {
		if *p == 0 {
			*p = v
		}
	}
	def(&o.HeartbeatInterval, 30*time.Second)
	def(&o.WelcomeTimeout, 15*time.Second)
	def(&o.RenewalRetry, time.Hour)
	def(&o.StableAfter, 60*time.Second)
	def(&o.RefusedRetry, 10*time.Minute)
	def(&o.BackoffMin, time.Second)
	def(&o.BackoffMax, 60*time.Second)
	def(&o.InstalledCloseWait, 30*time.Second)
	def(&o.InventoryInterval, 10*time.Minute)
	if o.Now == nil {
		o.Now = time.Now
	}
	if o.Sleep == nil {
		o.Sleep = sleep
	}
	if o.Dialer == nil {
		o.Dialer = &net.Dialer{Timeout: 15 * time.Second, KeepAlive: 30 * time.Second}
	}
	if o.NodeName == nil {
		o.NodeName = func() string { return "" }
	}
}

func sleep(ctx context.Context, d time.Duration) error {
	t := time.NewTimer(d)
	defer t.Stop()
	select {
	case <-ctx.Done():
		return ctx.Err()
	case <-t.C:
		return nil
	}
}

// Client runs the channel. Not safe for concurrent use.
type Client struct {
	o  Options
	bo *backoff.Backoff
	// lastRenewalRequest survives reconnections so a flapping connection does
	// not trigger a renewal request on every connect (retry every RenewalRetry).
	lastRenewalRequest time.Time
	warnedExpiry       bool
}

// New returns a client.
func New(o Options) *Client {
	o.defaults()
	return &Client{o: o, bo: backoff.New(o.BackoffMin, o.BackoffMax)}
}

// result describes how a session ended.
type result struct {
	welcomed    bool
	stable      time.Duration // time between Welcome and the end
	refused     *agentv1.Refused
	installed   bool // a renewed certificate was installed: reconnect with it
	unconfirmed bool // the session used a renewed certificate not yet accepted
	expired     bool // the connection failed while the node certificate was past NotAfter
	err         error
	fatal       error
}

// Run keeps the channel open until ctx ends. It returns nil on shutdown and
// an error only when the local state is unusable.
func (c *Client) Run(ctx context.Context) error {
	for {
		res := c.session(ctx)
		if ctx.Err() != nil {
			return nil
		}
		if res.fatal != nil {
			return res.fatal
		}
		if err := c.o.Sleep(ctx, c.nextDelay(res)); err != nil {
			return nil
		}
	}
}

// nextDelay applies the reconnection rules of the design to a finished session.
func (c *Client) nextDelay(res result) time.Duration {
	log := c.o.Log
	if res.stable >= c.o.StableAfter || res.installed {
		c.bo.Reset()
	}
	if res.expired && res.refused == nil {
		// The central's proxy refuses an expired client certificate in the TLS handshake,
		// before any Refused frame can be sent: treat it like Refused{UNKNOWN_NODE}.
		log.Error("cannot connect with an expired node certificate. Retrying every 10 minutes; "+
			"to use this node again, remove the agent and its state volume and add the node again",
			"retry_in", c.o.RefusedRetry.String())
		return c.o.RefusedRetry
	}
	if res.refused != nil {
		reason, detail := res.refused.GetReason(), res.refused.GetDetail()
		switch reason {
		case agentv1.RefusedReason_REFUSED_REASON_REVOKED, agentv1.RefusedReason_REFUSED_REASON_UNKNOWN_NODE:
			if res.unconfirmed {
				ok, err := c.o.Store.RollBack()
				if err != nil {
					log.Error("cannot restore the previous certificate", "error", err.Error())
				}
				if ok {
					log.Warn("the central refused the renewed certificate; using the previous one again",
						"reason", reason.String())
					c.bo.Reset()
					return c.bo.Next()
				}
			}
			log.Error("the central refused this node: it is revoked or unknown. Retrying every 10 minutes; "+
				"to use this node again, remove the agent and its state volume and add the node again",
				"reason", reason.String(), "detail", detail, "retry_in", c.o.RefusedRetry.String())
			return c.o.RefusedRetry
		case agentv1.RefusedReason_REFUSED_REASON_PROTOCOL_VERSION:
			log.Error("the central does not speak this agent's protocol version; update the agent. Retrying every 10 minutes",
				"detail", detail, "agent_protocol_versions", fmt.Sprint(version.ProtocolVersions),
				"retry_in", c.o.RefusedRetry.String())
			return c.o.RefusedRetry
		case agentv1.RefusedReason_REFUSED_REASON_SUPERSEDED:
			log.Warn("connection replaced by a newer connection of this node; is a second agent running with the same state?")
		default:
			log.Warn("connection refused by the central", "reason", reason.String(), "detail", detail)
		}
	}
	d := c.bo.Next()
	attrs := []any{"retry_in", d.Round(time.Millisecond).String()}
	if res.err != nil {
		attrs = append(attrs, "error", res.err.Error())
	}
	if res.installed {
		log.Info("reconnecting with the renewed certificate", attrs...)
	} else {
		log.Warn("channel closed", attrs...)
	}
	return d
}

// session opens one connection and serves it until it ends.
func (c *Client) session(ctx context.Context) result {
	id, err := c.o.Store.LoadIdentity()
	if err != nil {
		return result{fatal: fmt.Errorf("load node identity: %w", err)}
	}
	if c.o.Now().After(id.Cert.NotAfter) && !c.warnedExpiry {
		c.warnedExpiry = true
		c.o.Log.Error("the node certificate has expired; the central will refuse it. Remove the agent and its state volume and add the node again",
			"not_after", id.Cert.NotAfter.UTC().Format(time.RFC3339))
	}
	conn, closeTransport, err := c.dial(ctx, id)
	if err != nil {
		// Dial anyway with an expired certificate: the local clock may be the wrong one.
		return result{err: err, unconfirmed: id.Unconfirmed, expired: c.o.Now().After(id.Cert.NotAfter)}
	}
	defer closeTransport()
	s := &session{c: c, conn: conn, id: id}
	res := s.run(ctx)
	res.unconfirmed = id.Unconfirmed
	return res
}

func (c *Client) dial(ctx context.Context, id *state.Identity) (*websocket.Conn, func(), error) {
	tlsCfg := tlsclient.ChannelConfig(c.o.ServerName, id.CA, func() (*tls.Certificate, error) {
		tc := id.TLSCertificate()
		return &tc, nil
	})
	// A custom TLSClientConfig keeps net/http on HTTP/1.1, which the WebSocket
	// upgrade needs (net/http Transport docs, ForceAttemptHTTP2). No proxy.
	tr := &http.Transport{
		DialContext:         c.o.Dialer.DialContext,
		TLSClientConfig:     tlsCfg,
		TLSHandshakeTimeout: 15 * time.Second,
	}
	dctx, cancel := context.WithTimeout(ctx, dialTimeout)
	defer cancel()
	conn, resp, err := websocket.Dial(dctx, c.o.URL, &websocket.DialOptions{
		HTTPClient: &http.Client{Transport: tr},
		HTTPHeader: http.Header{"User-Agent": {"ferryway-agent/" + version.Version}},
	})
	if err != nil {
		tr.CloseIdleConnections()
		if resp != nil && resp.StatusCode != http.StatusSwitchingProtocols {
			return nil, nil, fmt.Errorf("channel upgrade refused with HTTP status %d", resp.StatusCode)
		}
		return nil, nil, fmt.Errorf("connect to the central: %w", err)
	}
	return conn, tr.CloseIdleConnections, nil
}

// session is one open connection.
type session struct {
	c       *Client
	conn    *websocket.Conn
	id      *state.Identity
	pending *pendingRenewal
}

func (s *session) send(f *agentv1.Frame) error {
	b, err := protocol.Encode(f)
	if err != nil {
		return fmt.Errorf("encode frame: %w", err)
	}
	if len(b) > MaxFrameSize {
		return fmt.Errorf("frame of %d bytes exceeds the %d byte limit", len(b), MaxFrameSize)
	}
	ctx, cancel := context.WithTimeout(context.Background(), writeTimeout)
	defer cancel()
	return s.conn.Write(ctx, websocket.MessageBinary, b)
}

type readResult struct {
	frame *agentv1.Frame
	err   error
}

func (s *session) readLoop(ctx context.Context, out chan<- readResult) {
	for {
		typ, b, err := s.conn.Read(ctx)
		if err == nil && typ != websocket.MessageBinary {
			_ = s.conn.Close(websocket.StatusUnsupportedData, "binary frames only")
			err = errors.New("the central sent a text frame")
		}
		var f *agentv1.Frame
		if err == nil {
			if f, err = protocol.Decode(b); err != nil {
				_ = s.conn.Close(websocket.StatusInvalidFramePayloadData, "invalid frame")
				err = errors.New("the central sent an invalid frame")
			}
		}
		select {
		case out <- readResult{frame: f, err: err}:
		case <-ctx.Done():
			return
		}
		if err != nil {
			return
		}
	}
}

func (s *session) run(ctx context.Context) (res result) {
	o := &s.c.o
	log := o.Log
	s.conn.SetReadLimit(MaxFrameSize)
	defer func() { _ = s.conn.CloseNow() }()

	readCtx, stopRead := context.WithCancel(context.Background())
	defer stopRead()
	// Operations started on this connection end with it.
	opsCtx, stopOps := context.WithCancel(context.Background())
	defer stopOps()
	var inventoryTick <-chan time.Time
	frames := make(chan readResult)
	go s.readLoop(readCtx, frames)

	var welcomedAt time.Time
	defer func() {
		if res.welcomed {
			res.stable = o.Now().Sub(welcomedAt)
		}
	}()

	if err := s.send(s.hello()); err != nil {
		res.err = fmt.Errorf("send hello: %w", err)
		return res
	}
	welcomeTimer := time.NewTimer(o.WelcomeTimeout)
	defer welcomeTimer.Stop()

	var heartbeat <-chan time.Time
	var renewal <-chan time.Time
	var renewalTimer *time.Timer
	var closeAfterInstall <-chan time.Time
	defer func() {
		if renewalTimer != nil {
			renewalTimer.Stop()
		}
	}()
	armRenewal := func() {
		if renewalTimer != nil {
			renewalTimer.Stop()
		}
		d := max(nextRenewal(s.id.Cert, s.c.lastRenewalRequest, o.RenewalRetry).Sub(o.Now()), 0)
		renewalTimer = time.NewTimer(d)
		renewal = renewalTimer.C
	}

	for {
		select {
		case <-ctx.Done():
			_ = s.conn.Close(websocket.StatusNormalClosure, "agent shutting down")
			return res

		case <-welcomeTimer.C:
			if !res.welcomed {
				_ = s.conn.Close(websocket.StatusPolicyViolation, "no welcome")
				res.err = fmt.Errorf("no Welcome from the central within %s", o.WelcomeTimeout)
				return res
			}

		case <-closeAfterInstall:
			_ = s.conn.Close(websocket.StatusNormalClosure, "reconnecting with the renewed certificate")
			return res

		case <-heartbeat:
			if err := s.send(s.heartbeat()); err != nil {
				res.err = fmt.Errorf("send heartbeat: %w", err)
				return res
			}
			go s.ping()

		case <-inventoryTick:
			go o.Ops.PushInventory(opsCtx, s.send)

		case <-renewal:
			if err := s.requestRenewal(); err != nil {
				res.err = err
				return res
			}
			renewalTimer = time.NewTimer(o.RenewalRetry)
			renewal = renewalTimer.C

		case r := <-frames:
			if r.err != nil {
				if res.err == nil {
					res.err = r.err
				}
				if res.refused == nil && websocket.CloseStatus(r.err) == CloseRefused {
					res.refused = &agentv1.Refused{Reason: agentv1.RefusedReason_REFUSED_REASON_UNKNOWN_NODE,
						Detail: "connection closed by the central with code 4403"}
				}
				return res
			}
			f := r.frame
			if !res.welcomed {
				switch b := f.Body.(type) {
				case *agentv1.Frame_Welcome:
					if err := s.onWelcome(b.Welcome); err != nil {
						_ = s.conn.Close(websocket.StatusPolicyViolation, "unsupported protocol version")
						res.refused = &agentv1.Refused{Reason: agentv1.RefusedReason_REFUSED_REASON_PROTOCOL_VERSION, Detail: err.Error()}
						return res
					}
					res.welcomed, welcomedAt = true, o.Now()
					resync := &agentv1.Resync{}
					if o.Long != nil {
						resync.Entries = o.Long.ResyncEntries()
					}
					if rs, ok := o.Ops.(resyncer); ok {
						resync.Entries = append(resync.Entries, rs.ResyncEntries(s.send)...)
					}
					if err := s.send(&agentv1.Frame{Body: &agentv1.Frame_Resync{Resync: resync}}); err != nil {
						res.err = fmt.Errorf("send resync: %w", err)
						return res
					}
					if err := s.send(s.heartbeat()); err != nil {
						res.err = fmt.Errorf("send heartbeat: %w", err)
						return res
					}
					if o.Long != nil {
						o.Long.Connected(s.send, b.Welcome.GetLogAcks())
						defer o.Long.Disconnected()
					}
					if ol, ok := o.Ops.(opsLong); ok {
						ol.Connected(s.send, b.Welcome.GetLogAcks())
						defer ol.Disconnected()
					}
					if o.Welcomed != nil {
						go o.Welcomed()
					}
					t := time.NewTicker(o.HeartbeatInterval)
					defer t.Stop()
					heartbeat = t.C
					armRenewal()
					if o.Ops != nil {
						go o.Ops.PushInventory(opsCtx, s.send)
						it := time.NewTicker(o.InventoryInterval)
						defer it.Stop()
						inventoryTick = it.C
					}
				case *agentv1.Frame_Refused:
					res.refused = b.Refused
					_ = s.conn.Close(websocket.StatusNormalClosure, "refused")
					return res
				default:
					_ = s.conn.Close(websocket.StatusPolicyViolation, "expected welcome")
					res.err = fmt.Errorf("unexpected %T before Welcome", f.Body)
					return res
				}
				continue
			}
			switch b := f.Body.(type) {
			case *agentv1.Frame_Refused:
				res.refused = b.Refused
				_ = s.conn.Close(websocket.StatusNormalClosure, "refused")
				return res
			case *agentv1.Frame_NewCertificate:
				installed, err := s.onNewCertificate(b.NewCertificate)
				if err != nil {
					log.Error("renewed certificate not installed", "error", err.Error())
					continue
				}
				if installed {
					res.installed = true
					if renewalTimer != nil {
						renewalTimer.Stop()
					}
					renewal = nil
					closeAfterInstall = time.After(o.InstalledCloseWait)
				}
			case *agentv1.Frame_Operation:
				if o.Ops != nil {
					go o.Ops.Handle(opsCtx, b.Operation, s.send)
					continue
				}
				// No operation runner: refuse explicitly so the central does not wait.
				err := s.send(&agentv1.Frame{Body: &agentv1.Frame_OperationRejected{OperationRejected: &agentv1.OperationRejected{
					OperationId: b.Operation.GetOperationId(),
					Reason:      agentv1.RejectReason_REJECT_REASON_UNKNOWN_TYPE,
					Detail:      "operation type not supported by this agent version",
				}}})
				if err != nil {
					res.err = fmt.Errorf("send operation rejected: %w", err)
					return res
				}
				log.Warn("operation rejected: unknown type", "operation_id", b.Operation.GetOperationId(), "type", b.Operation.GetType())
			case *agentv1.Frame_Cancel:
				if o.Ops != nil {
					o.Ops.Cancel(b.Cancel.GetOperationId())
				}
			case *agentv1.Frame_LogAck:
				if o.Long != nil {
					o.Long.AckLogs(b.LogAck.GetOperationId(), b.LogAck.GetSeq())
				}
				if ol, ok := o.Ops.(opsLong); ok {
					ol.AckLogs(b.LogAck.GetOperationId(), b.LogAck.GetSeq())
				}
			case *agentv1.Frame_BackupResultAck:
				if o.Long != nil {
					o.Long.AckResult(b.BackupResultAck.GetOperationId())
				}
				if ol, ok := o.Ops.(opsLong); ok {
					ol.AckResult(b.BackupResultAck.GetOperationId())
				}
			default:
				log.Debug("frame ignored", "type", fmt.Sprintf("%T", f.Body))
			}
		}
	}
}

func (s *session) hello() *agentv1.Frame {
	h := s.c.o.Docker.Snapshot()
	var types []string
	if tl, ok := s.c.o.Ops.(typeLister); ok {
		types = tl.OperationTypes()
	}
	return &agentv1.Frame{Body: &agentv1.Frame_Hello{Hello: &agentv1.Hello{
		OperationTypes:   types,
		AgentVersion:     version.Version,
		ProtocolVersions: slices.Clone(version.ProtocolVersions),
		NodeName:         s.c.o.NodeName(),
		DockerVersion:    h.Version,
		DockerEngineId:   h.EngineID,
		DockerApiVersion: h.APIVersion,
		Architecture:     runtime.GOARCH,
	}}}
}

func (s *session) heartbeat() *agentv1.Frame {
	h := s.c.o.Docker.Snapshot()
	var current string
	if s.c.o.Long != nil {
		current = s.c.o.Long.CurrentOperation()
	}
	if c, ok := s.c.o.Ops.(currentOperation); ok && current == "" {
		current = c.CurrentOperation()
	}
	return &agentv1.Frame{Body: &agentv1.Frame_Heartbeat{Heartbeat: &agentv1.Heartbeat{
		Docker:             &agentv1.DockerHealth{Reachable: h.Reachable, Error: h.Error, DockerVersion: h.Version},
		CurrentOperationId: current,
		AgentTimeUnixMs:    s.c.o.Now().UnixMilli(),
	}}}
}

// ping checks that the peer still answers; a silent half-open connection
// would otherwise only be noticed when TCP gives up.
func (s *session) ping() {
	ctx, cancel := context.WithTimeout(context.Background(), pingTimeout)
	defer cancel()
	if err := s.conn.Ping(ctx); err != nil {
		s.c.o.Log.Debug("ping failed, closing the connection", "error", err.Error())
		_ = s.conn.CloseNow()
	}
}

func (s *session) onWelcome(w *agentv1.Welcome) error {
	o := &s.c.o
	if !slices.Contains(version.ProtocolVersions, w.GetProtocolVersion()) {
		return fmt.Errorf("the central chose protocol version %d, the agent speaks %v", w.GetProtocolVersion(), version.ProtocolVersions)
	}
	now := o.Now()
	skew := time.UnixMilli(w.GetCentralTimeUnixMs()).Sub(now)
	attrs := []any{"node_id", w.GetNodeId(), "protocol_version", w.GetProtocolVersion(), "clock_skew_ms", skew.Milliseconds()}
	o.Log.Info("channel connected", attrs...)
	if skew > MaxClockSkew || skew < -MaxClockSkew {
		o.Log.Warn("clock differs from the central by more than 60 s; certificates depend on clocks, check time synchronisation",
			"clock_skew_ms", skew.Milliseconds())
	}
	if w.GetNodeId() != "" && w.GetNodeId() != s.id.NodeID {
		o.Log.Warn("the central reports a different node id than the one stored at enrolment",
			"stored_node_id", s.id.NodeID, "central_node_id", w.GetNodeId())
	}
	if s.id.Unconfirmed {
		if err := o.Store.ConfirmCurrent(); err != nil {
			o.Log.Error("cannot drop the previous certificate", "error", err.Error())
		} else {
			o.Log.Info("renewed certificate accepted by the central", "serial", SerialHex(s.id.Cert))
		}
	}
	return nil
}

// requestRenewal sends a CSR for a fresh key (one new key per request).
func (s *session) requestRenewal() error {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return err
	}
	csr, err := enroll.NewCSR(key)
	if err != nil {
		return err
	}
	now := s.c.o.Now()
	s.pending = &pendingRenewal{key: key, sentAt: now}
	s.c.lastRenewalRequest = now
	s.c.o.Log.Info("requesting certificate renewal", "current_not_after", s.id.Cert.NotAfter.UTC().Format(time.RFC3339))
	if err := s.send(&agentv1.Frame{Body: &agentv1.Frame_CertificateRenewalRequest{
		CertificateRenewalRequest: &agentv1.CertificateRenewalRequest{CsrPem: string(csr)},
	}}); err != nil {
		return fmt.Errorf("send renewal request: %w", err)
	}
	return nil
}

// onNewCertificate checks and installs a renewed certificate, then reports it.
func (s *session) onNewCertificate(nc *agentv1.NewCertificate) (bool, error) {
	if s.pending == nil {
		return false, errNoPendingRenewal
	}
	cert, err := state.ParseCertPEM([]byte(nc.GetCertificatePem()))
	if err != nil {
		return false, err
	}
	if !state.KeyMatches(s.pending.key, cert) {
		return false, errors.New("renewed certificate does not match the renewal key")
	}
	if err := state.CheckIssuedBy(cert, s.id.CA); err != nil {
		return false, err
	}
	if nc.GetSerial() != "" && !sameSerial(nc.GetSerial(), cert) {
		return false, errors.New("serial in the message differs from the certificate")
	}
	if err := s.c.o.Store.InstallRenewal(s.pending.key, []byte(nc.GetCertificatePem())); err != nil {
		return false, err
	}
	s.pending = nil
	s.c.lastRenewalRequest = time.Time{}
	serial := nc.GetSerial()
	if serial == "" {
		serial = SerialHex(cert)
	}
	s.c.o.Log.Info("renewed certificate installed", "serial", SerialHex(cert),
		"not_after", cert.NotAfter.UTC().Format(time.RFC3339))
	if err := s.send(&agentv1.Frame{Body: &agentv1.Frame_CertificateInstalled{
		CertificateInstalled: &agentv1.CertificateInstalled{Serial: serial},
	}}); err != nil {
		// Installed locally anyway: the next connection uses the new certificate;
		// if the central never marked it active it refuses it and Run rolls back.
		s.c.o.Log.Warn("could not report the installed certificate", "error", err.Error())
	}
	return true, nil
}
