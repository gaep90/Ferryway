package enroll

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"errors"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"ferryway/agent/internal/config"
	"ferryway/agent/internal/state"
	"ferryway/agent/internal/testpki"
)

const (
	testToken = "tok-example-0123456789"
	testNode  = "0190c0de-0000-7000-8000-000000000002"
)

type fixture struct {
	ca   *testpki.CA
	srv  *httptest.Server
	hits atomic.Int32
	logs bytes.Buffer
	e    *Enroller
}

func newFixture(t *testing.T, handler func(w http.ResponseWriter, req request, f *fixture)) *fixture {
	t.Helper()
	f := &fixture{ca: testpki.NewCA(t)}
	f.srv = httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.hits.Add(1)
		if r.URL.Path != Path || r.Method != http.MethodPost {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		var req request
		if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		handler(w, req, f)
	}))
	f.srv.TLS = &tls.Config{Certificates: []tls.Certificate{f.ca.ServerCert(t, "127.0.0.1")}}
	f.srv.StartTLS()
	t.Cleanup(f.srv.Close)
	store, err := state.Open(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	f.e = &Enroller{
		Endpoint: f.srv.URL + Path, ServerName: "127.0.0.1", Pin: f.ca.Fingerprint(),
		Token: config.NewSecret(testToken), Store: store,
		Log: slog.New(slog.NewJSONHandler(&f.logs, &slog.HandlerOptions{Level: slog.LevelDebug})),
	}
	return f
}

func facts() Facts {
	return Facts{NodeName: "node-example", AgentVersion: "0.0.0-dev", DockerVersion: "29.1.0",
		DockerEngineID: "engine-id-example", Architecture: "amd64"}
}

func TestEnrollSuccess(t *testing.T) {
	var got request
	f := newFixture(t, func(w http.ResponseWriter, req request, f *fixture) {
		got = req
		if req.Token != testToken {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		cert := f.ca.SignCSR(t, req.CSRPEM, testNode, 90*24*time.Hour)
		_ = json.NewEncoder(w).Encode(response{NodeID: testNode,
			CertificatePEM: string(testpki.CertPEM(cert)), CAPEM: string(f.ca.PEM())})
	})
	if err := f.e.Enroll(context.Background(), facts()); err != nil {
		t.Fatal(err)
	}
	if got.NodeName != "node-example" || got.DockerEngineID != "engine-id-example" || got.Architecture != "amd64" ||
		got.AgentVersion == "" || got.DockerVersion != "29.1.0" || !strings.Contains(got.CSRPEM, "CERTIFICATE REQUEST") {
		t.Fatalf("request %+v", got)
	}
	id, err := f.e.Store.LoadIdentity()
	if err != nil {
		t.Fatal(err)
	}
	if id.NodeID != testNode || !id.CA.Equal(f.ca.Cert) {
		t.Fatalf("identity %+v", id)
	}
	if strings.Contains(f.logs.String(), testToken) {
		t.Fatal("token in logs")
	}
}

func TestEnrollTokenRejected(t *testing.T) {
	f := newFixture(t, func(w http.ResponseWriter, _ request, _ *fixture) {
		w.WriteHeader(http.StatusUnauthorized)
		_, _ = w.Write([]byte(`{"detail":"enrolment refused"}`))
	})
	err := f.e.Run(context.Background(), facts)
	if !errors.Is(err, ErrTokenRejected) {
		t.Fatalf("err %v", err)
	}
	if f.e.Store.Enrolled() {
		t.Fatal("enrolled after refusal")
	}
	if strings.Contains(err.Error()+f.logs.String(), testToken) {
		t.Fatal("token leaked")
	}
}

func TestEnrollRateLimited(t *testing.T) {
	f := newFixture(t, func(w http.ResponseWriter, _ request, _ *fixture) {
		w.Header().Set("Retry-After", "7")
		w.WriteHeader(http.StatusTooManyRequests)
	})
	err := f.e.Enroll(context.Background(), facts())
	var re *RetryError
	if !errors.As(err, &re) || re.RetryAfter != 7*time.Second {
		t.Fatalf("err %v", err)
	}
}

func TestEnrollWrongPinSendsNothing(t *testing.T) {
	f := newFixture(t, func(w http.ResponseWriter, _ request, _ *fixture) { w.WriteHeader(http.StatusOK) })
	f.e.Pin = testpki.NewCA(t).Fingerprint()
	err := f.e.Enroll(context.Background(), facts())
	var re *RetryError
	if !errors.As(err, &re) {
		t.Fatalf("err %v", err)
	}
	if f.hits.Load() != 0 {
		t.Fatal("request sent despite pin mismatch")
	}
	if _, err := f.e.Store.LoadCA(); err == nil {
		t.Fatal("CA saved despite pin mismatch")
	}
}

func TestEnrollRejectsForeignCertificate(t *testing.T) {
	f := newFixture(t, func(w http.ResponseWriter, req request, f *fixture) {
		other := testpki.NewCA(t)
		cert := other.SignCSR(t, req.CSRPEM, testNode, time.Hour)
		_ = json.NewEncoder(w).Encode(response{NodeID: testNode,
			CertificatePEM: string(testpki.CertPEM(cert)), CAPEM: string(f.ca.PEM())})
	})
	if err := f.e.Enroll(context.Background(), facts()); err == nil {
		t.Fatal("expected error")
	}
	if f.e.Store.Enrolled() {
		t.Fatal("enrolled with a foreign certificate")
	}
}

func TestRetryAfter(t *testing.T) {
	if retryAfter("30") != 30*time.Second || retryAfter("") != rateLimitDelay || retryAfter("Wed, 21 Oct 2026 07:28:00 GMT") != rateLimitDelay {
		t.Fatal("retryAfter")
	}
}

func TestEnrollProxyRefusalIsRetried(t *testing.T) {
	f := newFixture(t, func(w http.ResponseWriter, _ request, _ *fixture) {
		w.WriteHeader(http.StatusForbidden)
	})
	err := f.e.Enroll(context.Background(), facts())
	var re *RetryError
	if errors.Is(err, ErrTokenRejected) || !errors.As(err, &re) || re.MaybeProcessed {
		t.Fatalf("err %v", err)
	}
	if !strings.Contains(err.Error(), "403") {
		t.Fatalf("status missing from %q", err.Error())
	}
}

func TestEnrollRetriesReuseTheKey(t *testing.T) {
	var csrs []string
	f := newFixture(t, func(w http.ResponseWriter, req request, f *fixture) {
		csrs = append(csrs, req.CSRPEM)
		if len(csrs) == 1 {
			// The central committed but the answer was lost on the way (proxy error).
			w.WriteHeader(http.StatusBadGateway)
			return
		}
		w.WriteHeader(http.StatusUnauthorized) // the token is now used
	})
	err := f.e.Run(context.Background(), facts)
	if !errors.Is(err, ErrTokenRejected) {
		t.Fatalf("err %v", err)
	}
	if len(csrs) != 2 {
		t.Fatalf("%d attempts", len(csrs))
	}
	pub := func(p string) []byte {
		block, _ := pem.Decode([]byte(p))
		csr, err := x509.ParseCertificateRequest(block.Bytes)
		if err != nil {
			t.Fatal(err)
		}
		der, err := x509.MarshalPKIXPublicKey(csr.PublicKey)
		if err != nil {
			t.Fatal(err)
		}
		return der
	}
	if !bytes.Equal(pub(csrs[0]), pub(csrs[1])) {
		t.Fatal("a retry generated a new key")
	}
	if !strings.Contains(f.logs.String(), "may have succeeded") {
		t.Fatalf("no hint about the lost answer in %s", f.logs.String())
	}
	// A restart reuses the stored key as well.
	key, err := f.e.Store.LoadKey()
	if err != nil {
		t.Fatal(err)
	}
	again, err := f.e.nodeKey()
	if err != nil || !again.Equal(key) {
		t.Fatalf("key not reused: %v", err)
	}
}
