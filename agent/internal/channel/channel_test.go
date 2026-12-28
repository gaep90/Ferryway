package channel

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/coder/websocket"

	"ferryway/agent/internal/dockerx"
	"ferryway/agent/internal/protocol"
	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
	"ferryway/agent/internal/state"
	"ferryway/agent/internal/testpki"
)

const testNodeID = "0190c0de-0000-7000-8000-000000000003"

type staticHealth struct{}

func (staticHealth) Snapshot() dockerx.Health {
	return dockerx.Health{Reachable: true, Version: "29.1.0", APIVersion: "1.52", EngineID: "engine-id-example", Name: "node-example"}
}

// peer is one accepted connection on the fake central.
type peer struct {
	t    *testing.T
	conn *websocket.Conn
	cert *x509.Certificate
}

func (p *peer) read() *agentv1.Frame {
	p.t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	typ, b, err := p.conn.Read(ctx)
	if err != nil {
		p.t.Errorf("central read: %v", err)
		return &agentv1.Frame{}
	}
	if typ != websocket.MessageBinary {
		p.t.Errorf("text frame from agent")
	}
	f, err := protocol.Decode(b)
	if err != nil {
		p.t.Errorf("decode: %v", err)
		return &agentv1.Frame{}
	}
	return f
}

// readUntil skips heartbeats until a frame for which match returns true.
func (p *peer) readUntil(match func(*agentv1.Frame) bool) *agentv1.Frame {
	p.t.Helper()
	for i := 0; i < 50; i++ {
		f := p.read()
		if f.Body == nil || match(f) {
			return f
		}
	}
	p.t.Error("expected frame not received")
	return &agentv1.Frame{}
}

func (p *peer) write(f *agentv1.Frame) {
	p.t.Helper()
	b, _ := protocol.Encode(f)
	if err := p.conn.Write(context.Background(), websocket.MessageBinary, b); err != nil {
		p.t.Errorf("central write: %v", err)
	}
}

func (p *peer) welcome() {
	p.write(&agentv1.Frame{Body: &agentv1.Frame_Welcome{Welcome: &agentv1.Welcome{
		ProtocolVersion: 1, CentralTimeUnixMs: time.Now().UnixMilli(), NodeId: testNodeID}}})
}

func (p *peer) refuse(reason agentv1.RefusedReason) {
	p.write(&agentv1.Frame{Body: &agentv1.Frame_Refused{Refused: &agentv1.Refused{Reason: reason, Detail: "test"}}})
	_ = p.conn.Close(CloseRefused, "refused")
}

// fakeCentral serves the channel with mTLS; script(i, peer) handles the i-th connection.
type fakeCentral struct {
	ca    *testpki.CA
	srv   *httptest.Server
	store *state.Store
	logs  *syncBuffer
}

type syncBuffer struct {
	mu sync.Mutex
	b  bytes.Buffer
}

func (s *syncBuffer) Write(p []byte) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.b.Write(p)
}

func (s *syncBuffer) String() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.b.String()
}

func newFakeCentral(t *testing.T, notBefore, notAfter time.Time, script func(i int, p *peer)) *fakeCentral {
	t.Helper()
	fc := &fakeCentral{ca: testpki.NewCA(t), logs: &syncBuffer{}}
	var mu sync.Mutex
	n := 0
	fc.srv = httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/agent/v1/channel" {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		c, err := websocket.Accept(w, r, nil)
		if err != nil {
			return
		}
		defer c.CloseNow()
		c.SetReadLimit(MaxFrameSize)
		mu.Lock()
		i := n
		n++
		mu.Unlock()
		script(i, &peer{t: t, conn: c, cert: r.TLS.PeerCertificates[0]})
	}))
	fc.srv.TLS = &tls.Config{
		Certificates: []tls.Certificate{fc.ca.ServerCert(t, "127.0.0.1")},
		ClientAuth:   tls.RequireAndVerifyClientCert,
		ClientCAs:    fc.ca.Pool(),
	}
	fc.srv.StartTLS()
	t.Cleanup(fc.srv.Close)

	store, err := state.Open(filepath.Join(t.TempDir(), "state"))
	if err != nil {
		t.Fatal(err)
	}
	key := testpki.NewKey(t)
	cert := fc.ca.ClientCert(t, &key.PublicKey, testNodeID, notBefore, notAfter)
	if err := store.SaveCA(fc.ca.Cert); err != nil {
		t.Fatal(err)
	}
	if err := store.SaveKey(key); err != nil {
		t.Fatal(err)
	}
	if err := store.SaveEnrolment(testNodeID, testpki.CertPEM(cert), time.Now()); err != nil {
		t.Fatal(err)
	}
	fc.store = store
	return fc
}

func (fc *fakeCentral) client(sleep func(context.Context, time.Duration) error) *Client {
	return New(Options{
		URL:               strings.Replace(fc.srv.URL, "https://", "wss://", 1) + "/agent/v1/channel",
		ServerName:        "127.0.0.1",
		Store:             fc.store,
		Docker:            staticHealth{},
		NodeName:          func() string { return "node-example" },
		Log:               slog.New(slog.NewJSONHandler(fc.logs, &slog.HandlerOptions{Level: slog.LevelDebug})),
		HeartbeatInterval: 50 * time.Millisecond,
		WelcomeTimeout:    2 * time.Second,
		Sleep:             sleep,
	})
}

// runUntil runs the client until done is closed; sleeps are recorded.
func runUntil(t *testing.T, c *Client, done <-chan struct{}) []time.Duration {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	var mu sync.Mutex
	var delays []time.Duration
	c.o.Sleep = func(ctx context.Context, d time.Duration) error {
		mu.Lock()
		delays = append(delays, d)
		mu.Unlock()
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(10 * time.Millisecond):
			return nil
		}
	}
	errc := make(chan error, 1)
	go func() { errc <- c.Run(ctx) }()
	select {
	case <-done:
	case <-time.After(15 * time.Second):
		t.Error("timeout waiting for the scenario")
	}
	cancel()
	select {
	case err := <-errc:
		if err != nil {
			t.Errorf("Run: %v", err)
		}
	case <-time.After(15 * time.Second):
		t.Fatal("Run did not stop")
	}
	mu.Lock()
	defer mu.Unlock()
	return delays
}

// doneOnce returns a channel and a function closing it once.
func doneOnce() (chan struct{}, func()) {
	done := make(chan struct{})
	var once sync.Once
	return done, func() { once.Do(func() { close(done) }) }
}

func TestHandshakeHeartbeatAndRevoked(t *testing.T) {
	done, finish := doneOnce()
	var hello *agentv1.Hello
	var hb *agentv1.Heartbeat
	var rejected *agentv1.OperationRejected
	fc := newFakeCentral(t, time.Now().Add(-time.Hour), time.Now().Add(24*time.Hour), func(i int, p *peer) {
		if i > 0 {
			finish()
			return
		}
		hello = p.read().GetHello()
		p.welcome()
		if p.read().GetResync() == nil {
			t.Error("expected Resync after Welcome")
		}
		hb = p.read().GetHeartbeat()
		p.read() // second heartbeat after the interval
		p.write(&agentv1.Frame{Body: &agentv1.Frame_Operation{Operation: &agentv1.Operation{OperationId: "op-1", Type: "backup"}}})
		rejected = p.readUntil(func(f *agentv1.Frame) bool { return f.GetOperationRejected() != nil }).GetOperationRejected()
		p.refuse(agentv1.RefusedReason_REFUSED_REASON_REVOKED)
	})
	c := fc.client(nil)
	delays := runUntil(t, c, done)

	if hello.GetNodeName() != "node-example" || hello.GetDockerVersion() != "29.1.0" || hello.GetDockerEngineId() != "engine-id-example" ||
		hello.GetDockerApiVersion() != "1.52" || len(hello.GetProtocolVersions()) == 0 || hello.GetArchitecture() == "" {
		t.Errorf("hello %v", hello)
	}
	if !hb.GetDocker().GetReachable() || hb.GetAgentTimeUnixMs() == 0 {
		t.Errorf("heartbeat %v", hb)
	}
	if rejected.GetOperationId() != "op-1" || rejected.GetReason() != agentv1.RejectReason_REJECT_REASON_UNKNOWN_TYPE {
		t.Errorf("rejected %v", rejected)
	}
	if len(delays) == 0 || delays[0] != c.o.RefusedRetry {
		t.Errorf("delays after REVOKED %v, want %v first", delays, c.o.RefusedRetry)
	}
	if !strings.Contains(fc.logs.String(), "revoked or unknown") {
		t.Error("refusal not logged clearly")
	}
}

func TestProtocolVersionRefused(t *testing.T) {
	done, finish := doneOnce()
	fc := newFakeCentral(t, time.Now().Add(-time.Hour), time.Now().Add(24*time.Hour), func(i int, p *peer) {
		if i > 0 {
			finish()
			return
		}
		p.read()
		p.refuse(agentv1.RefusedReason_REFUSED_REASON_PROTOCOL_VERSION)
	})
	c := fc.client(nil)
	delays := runUntil(t, c, done)
	if len(delays) == 0 || delays[0] != 10*time.Minute {
		t.Errorf("delays %v", delays)
	}
}

func TestSupersededUsesBackoff(t *testing.T) {
	done, finish := doneOnce()
	fc := newFakeCentral(t, time.Now().Add(-time.Hour), time.Now().Add(24*time.Hour), func(i int, p *peer) {
		if i > 0 {
			finish()
			return
		}
		p.read()
		p.welcome()
		p.refuse(agentv1.RefusedReason_REFUSED_REASON_SUPERSEDED)
	})
	c := fc.client(nil)
	delays := runUntil(t, c, done)
	if len(delays) == 0 || delays[0] > time.Second {
		t.Errorf("delays %v", delays)
	}
}

// Renewal at 2/3 of the lifetime: CSR with a new key, install, report, reconnect
// with the new certificate, which is then confirmed.
func TestRenewal(t *testing.T) {
	done := make(chan struct{})
	var oldCert, newCert *x509.Certificate
	var installedSerial string
	nb := time.Now().Add(-2 * time.Hour)
	var fc *fakeCentral
	fc = newFakeCentral(t, nb, nb.Add(150*time.Minute), func(i int, p *peer) {
		switch i {
		case 0:
			oldCert = p.cert
			p.read()
			p.welcome()
			req := p.readUntil(func(f *agentv1.Frame) bool { return f.GetCertificateRenewalRequest() != nil })
			newCert = fc.ca.SignCSR(t, req.GetCertificateRenewalRequest().GetCsrPem(), testNodeID, 90*24*time.Hour)
			p.write(&agentv1.Frame{Body: &agentv1.Frame_NewCertificate{NewCertificate: &agentv1.NewCertificate{
				CertificatePem: string(testpki.CertPEM(newCert)), Serial: SerialHex(newCert),
				NotAfterUnixMs: newCert.NotAfter.UnixMilli()}}})
			installedSerial = p.readUntil(func(f *agentv1.Frame) bool { return f.GetCertificateInstalled() != nil }).
				GetCertificateInstalled().GetSerial()
			_ = p.conn.Close(websocket.StatusNormalClosure, "renewed")
		case 1:
			if !p.cert.Equal(newCert) {
				t.Error("second connection did not use the renewed certificate")
			}
			p.read()
			p.welcome()
			p.read() // resync: Welcome handled, previous pair dropped
			close(done)
			<-p.conn.CloseRead(context.Background()).Done()
		default:
			<-done
		}
	})
	c := fc.client(nil)
	runUntil(t, c, done)
	if newCert == nil || installedSerial != SerialHex(newCert) {
		t.Fatalf("installed serial %q", installedSerial)
	}
	id, err := fc.store.LoadIdentity()
	if err != nil {
		t.Fatal(err)
	}
	if !id.Cert.Equal(newCert) || id.Unconfirmed || id.Cert.Equal(oldCert) {
		t.Fatal("renewed certificate not installed and confirmed")
	}
	if id.Key.PublicKey.Equal(oldCert.PublicKey) {
		t.Fatal("renewal reused the old key")
	}
	if _, err := os.Stat(filepath.Join(fc.store.Dir(), "prev-cert.pem")); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("previous certificate kept after confirmation")
	}
}

// An installed renewal clears the hourly retry delay: a renewed certificate that is itself due
// (short lifetime) is renewed on the next connection, not an hour after the previous request.
func TestRenewalOfRenewedCertificateNotDelayed(t *testing.T) {
	done, finish := doneOnce()
	nb := time.Now().Add(-2 * time.Hour)
	var fc *fakeCentral
	fc = newFakeCentral(t, nb, nb.Add(150*time.Minute), func(i int, p *peer) {
		switch i {
		case 0:
			p.read()
			p.welcome()
			req := p.readUntil(func(f *agentv1.Frame) bool { return f.GetCertificateRenewalRequest() != nil })
			// Valid from one minute ago for 20 s more: already past two thirds of its lifetime.
			newCert := fc.ca.SignCSR(t, req.GetCertificateRenewalRequest().GetCsrPem(), testNodeID, 20*time.Second)
			p.write(&agentv1.Frame{Body: &agentv1.Frame_NewCertificate{NewCertificate: &agentv1.NewCertificate{
				CertificatePem: string(testpki.CertPEM(newCert)), Serial: SerialHex(newCert)}}})
			p.readUntil(func(f *agentv1.Frame) bool { return f.GetCertificateInstalled() != nil })
			_ = p.conn.Close(websocket.StatusNormalClosure, "renewed")
		case 1:
			p.read()
			p.welcome()
			if req := p.readUntil(func(f *agentv1.Frame) bool { return f.GetCertificateRenewalRequest() != nil }); req.GetCertificateRenewalRequest() == nil {
				t.Error("the renewed certificate was not renewed again")
			}
			finish()
			<-p.conn.CloseRead(context.Background()).Done()
		default:
			<-done
		}
	})
	runUntil(t, fc.client(nil), done)
}

// The central refuses a renewed certificate it never activated: the agent goes back to the previous one.
func TestRenewalRollBackOnRefusal(t *testing.T) {
	done := make(chan struct{})
	var oldCert, newCert *x509.Certificate
	nb := time.Now().Add(-2 * time.Hour)
	var fc *fakeCentral
	fc = newFakeCentral(t, nb, nb.Add(150*time.Minute), func(i int, p *peer) {
		switch i {
		case 0:
			oldCert = p.cert
			p.read()
			p.welcome()
			req := p.readUntil(func(f *agentv1.Frame) bool { return f.GetCertificateRenewalRequest() != nil })
			newCert = fc.ca.SignCSR(t, req.GetCertificateRenewalRequest().GetCsrPem(), testNodeID, time.Hour)
			p.write(&agentv1.Frame{Body: &agentv1.Frame_NewCertificate{NewCertificate: &agentv1.NewCertificate{
				CertificatePem: string(testpki.CertPEM(newCert)), Serial: SerialHex(newCert)}}})
			p.readUntil(func(f *agentv1.Frame) bool { return f.GetCertificateInstalled() != nil })
			_ = p.conn.Close(websocket.StatusNormalClosure, "renewed")
		case 1:
			if !p.cert.Equal(newCert) {
				t.Error("expected the renewed certificate")
			}
			p.read()
			p.refuse(agentv1.RefusedReason_REFUSED_REASON_UNKNOWN_NODE)
		case 2:
			if !p.cert.Equal(oldCert) {
				t.Error("expected the previous certificate after the refusal")
			}
			close(done)
		default:
			<-done
		}
	})
	c := fc.client(nil)
	delays := runUntil(t, c, done)
	for _, d := range delays {
		if d >= 10*time.Minute {
			t.Errorf("rollback should not wait the refused delay: %v", delays)
		}
	}
}

func TestGracefulShutdown(t *testing.T) {
	welcomed := make(chan struct{})
	closed := make(chan websocket.StatusCode, 1)
	fc := newFakeCentral(t, time.Now().Add(-time.Hour), time.Now().Add(24*time.Hour), func(i int, p *peer) {
		p.read()
		p.welcome()
		close(welcomed)
		for {
			if _, _, err := p.conn.Read(context.Background()); err != nil {
				closed <- websocket.CloseStatus(err)
				return
			}
		}
	})
	c := fc.client(nil)
	runUntil(t, c, welcomed)
	select {
	case code := <-closed:
		if code != websocket.StatusNormalClosure {
			t.Errorf("close code %v", code)
		}
	case <-time.After(5 * time.Second):
		t.Error("central did not see the close")
	}
}

func TestBackoffResetAfterStableConnection(t *testing.T) {
	c := New(Options{Log: slog.New(slog.NewTextHandler(&bytes.Buffer{}, nil))})
	c.bo.Rand = func() float64 { return 0.999 }
	for i := 0; i < 10; i++ {
		c.nextDelay(result{stable: time.Second})
	}
	if c.bo.Ceiling() != 60*time.Second {
		t.Fatalf("ceiling %v", c.bo.Ceiling())
	}
	if d := c.nextDelay(result{welcomed: true, stable: 61 * time.Second}); d > time.Second {
		t.Fatalf("delay after a stable connection %v", d)
	}
}

func TestDialFailureIsNotFatal(t *testing.T) {
	fc := newFakeCentral(t, time.Now().Add(-time.Hour), time.Now().Add(time.Hour), func(int, *peer) {})
	c := fc.client(nil)
	c.o.URL = "wss://127.0.0.1:1/agent/v1/channel"
	res := c.session(context.Background())
	if res.err == nil || res.fatal != nil {
		t.Fatalf("result %+v", res)
	}
}

func TestExpiredCertificateRetriesSlowly(t *testing.T) {
	// The proxy refuses an expired client certificate in the TLS handshake: no Refused frame,
	// only a dial error. The agent must then wait RefusedRetry, not the fast backoff.
	fc := newFakeCentral(t, time.Now().Add(-time.Hour), time.Now().Add(time.Hour), func(int, *peer) {})
	c := fc.client(nil)
	c.o.URL = "wss://127.0.0.1:1/agent/v1/channel"
	c.o.Now = func() time.Time { return time.Now().Add(2 * time.Hour) } // past NotAfter
	res := c.session(context.Background())
	if res.err == nil || !res.expired {
		t.Fatalf("result %+v", res)
	}
	if d := c.nextDelay(res); d != c.o.RefusedRetry {
		t.Fatalf("delay %v, want %v", d, c.o.RefusedRetry)
	}
	// A valid certificate with the same dial error keeps the fast backoff.
	if d := c.nextDelay(result{err: res.err}); d >= c.o.RefusedRetry {
		t.Fatalf("delay %v for a valid certificate", d)
	}
}

// fakeOps records what the channel hands to the operation runner.
type fakeOps struct {
	mu        sync.Mutex
	handled   []string
	cancelled []string
	pushes    int
}

func (f *fakeOps) Handle(_ context.Context, op *agentv1.Operation, send func(*agentv1.Frame) error) {
	f.mu.Lock()
	f.handled = append(f.handled, op.GetOperationId())
	f.mu.Unlock()
	_ = send(&agentv1.Frame{Body: &agentv1.Frame_OperationAccepted{OperationAccepted: &agentv1.OperationAccepted{OperationId: op.GetOperationId()}}})
}

func (f *fakeOps) Cancel(id string) {
	f.mu.Lock()
	f.cancelled = append(f.cancelled, id)
	f.mu.Unlock()
}

func (f *fakeOps) PushInventory(_ context.Context, send func(*agentv1.Frame) error) {
	f.mu.Lock()
	f.pushes++
	f.mu.Unlock()
	_ = send(&agentv1.Frame{Body: &agentv1.Frame_Inventory{Inventory: &agentv1.Inventory{InventoryId: "inv-1", ChunkCount: 1}}})
}

func (f *fakeOps) OperationTypes() []string { return []string{"inventory", "migration.check"} }

func TestOperationsRouted(t *testing.T) {
	done, finish := doneOnce()
	ops := &fakeOps{}
	var hello *agentv1.Hello
	var pushed, accepted *agentv1.Frame
	fc := newFakeCentral(t, time.Now().Add(-time.Hour), time.Now().Add(24*time.Hour), func(i int, p *peer) {
		if i > 0 {
			finish()
			return
		}
		hello = p.read().GetHello()
		p.welcome()
		// Unsolicited inventory after Resync.
		pushed = p.readUntil(func(f *agentv1.Frame) bool { return f.GetInventory() != nil })
		p.write(&agentv1.Frame{Body: &agentv1.Frame_Operation{Operation: &agentv1.Operation{OperationId: "op-7", Type: "inventory"}}})
		accepted = p.readUntil(func(f *agentv1.Frame) bool { return f.GetOperationAccepted() != nil })
		p.write(&agentv1.Frame{Body: &agentv1.Frame_Cancel{Cancel: &agentv1.Cancel{OperationId: "op-7"}}})
		// A second unsolicited inventory after the interval.
		p.readUntil(func(f *agentv1.Frame) bool { return f.GetInventory() != nil })
		p.refuse(agentv1.RefusedReason_REFUSED_REASON_SUPERSEDED)
	})
	c := fc.client(nil)
	c.o.Ops = ops
	c.o.InventoryInterval = 100 * time.Millisecond
	runUntil(t, c, done)
	// Phase 2 (P3): the operation types travel in Hello.
	if !slices.Equal(hello.GetOperationTypes(), []string{"inventory", "migration.check"}) {
		t.Fatalf("hello types %v", hello.GetOperationTypes())
	}
	if pushed.GetInventory().GetInventoryId() != "inv-1" || accepted.GetOperationAccepted().GetOperationId() != "op-7" {
		t.Fatalf("pushed %v accepted %v", pushed, accepted)
	}
	ops.mu.Lock()
	defer ops.mu.Unlock()
	if len(ops.handled) != 1 || ops.pushes < 2 || len(ops.cancelled) != 1 || ops.cancelled[0] != "op-7" {
		t.Fatalf("handled %v pushes %d cancelled %v", ops.handled, ops.pushes, ops.cancelled)
	}
}
