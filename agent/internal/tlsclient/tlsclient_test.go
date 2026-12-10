package tlsclient

import (
	"crypto/tls"
	"crypto/x509"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"ferryway/agent/internal/testpki"
)

// pinServer starts a TLS server presenting cert and counting the HTTP requests it receives.
func pinServer(t *testing.T, cert tls.Certificate) (*httptest.Server, *atomic.Int32) {
	t.Helper()
	var hits atomic.Int32
	srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		hits.Add(1)
		w.WriteHeader(http.StatusNoContent)
	}))
	srv.TLS = &tls.Config{Certificates: []tls.Certificate{cert}}
	srv.StartTLS()
	t.Cleanup(srv.Close)
	return srv, &hits
}

func get(srv *httptest.Server, cfg *tls.Config) error {
	c := &http.Client{Timeout: 5 * time.Second, Transport: &http.Transport{TLSClientConfig: cfg}}
	resp, err := c.Get(srv.URL)
	if err != nil {
		return err
	}
	return resp.Body.Close()
}

func TestPinnedRightPin(t *testing.T) {
	ca := testpki.NewCA(t)
	srv, hits := pinServer(t, ca.ServerCert(t, "127.0.0.1"))
	var got *x509.Certificate
	if err := get(srv, PinnedConfig("127.0.0.1", ca.Fingerprint(), func(c *x509.Certificate) { got = c })); err != nil {
		t.Fatal(err)
	}
	if got == nil || !got.Equal(ca.Cert) || hits.Load() != 1 {
		t.Fatalf("CA not captured or request missing (hits %d)", hits.Load())
	}
}

func TestPinnedWrongPin(t *testing.T) {
	ca := testpki.NewCA(t)
	other := testpki.NewCA(t)
	srv, hits := pinServer(t, ca.ServerCert(t, "127.0.0.1"))
	err := get(srv, PinnedConfig("127.0.0.1", other.Fingerprint(), nil))
	if err == nil || !strings.Contains(err.Error(), ErrPinMismatch.Error()) {
		t.Fatalf("expected pin mismatch, got %v", err)
	}
	if hits.Load() != 0 {
		t.Fatal("request sent before the pin check passed")
	}
}

func TestPinnedMissingCAInChain(t *testing.T) {
	ca := testpki.NewCA(t)
	cert := ca.ServerCert(t, "127.0.0.1")
	cert.Certificate = cert.Certificate[:1] // leaf only
	srv, hits := pinServer(t, cert)
	if err := get(srv, PinnedConfig("127.0.0.1", ca.Fingerprint(), nil)); err == nil {
		t.Fatal("expected failure when the CA is not in the chain")
	}
	if hits.Load() != 0 {
		t.Fatal("request sent before the pin check passed")
	}
}

func TestPinnedWrongHost(t *testing.T) {
	ca := testpki.NewCA(t)
	srv, _ := pinServer(t, ca.ServerCert(t, "central.example.test"))
	if err := get(srv, PinnedConfig("127.0.0.1", ca.Fingerprint(), nil)); err == nil {
		t.Fatal("expected host mismatch")
	}
}

// A chain whose pinned certificate is present but did not sign the leaf.
func TestPinnedCAPresentButNotIssuer(t *testing.T) {
	ca := testpki.NewCA(t)
	rogue := testpki.NewCA(t)
	cert := rogue.ServerCert(t, "127.0.0.1")
	cert.Certificate = [][]byte{cert.Certificate[0], ca.Cert.Raw}
	srv, hits := pinServer(t, cert)
	if err := get(srv, PinnedConfig("127.0.0.1", ca.Fingerprint(), nil)); err == nil {
		t.Fatal("expected failure: leaf not signed by the pinned CA")
	}
	if hits.Load() != 0 {
		t.Fatal("request sent")
	}
}

// The pinned certificate must be a CA: pinning the leaf itself is refused.
func TestPinnedLeafIsNotCA(t *testing.T) {
	ca := testpki.NewCA(t)
	cert := ca.ServerCert(t, "127.0.0.1")
	if _, err := VerifyPinned([]*x509.Certificate{cert.Leaf, ca.Cert}, "127.0.0.1", Fingerprint(cert.Leaf)); err == nil {
		t.Fatal("expected refusal of a non-CA pin")
	}
}

func TestChannelConfigMutualTLS(t *testing.T) {
	ca := testpki.NewCA(t)
	key := testpki.NewKey(t)
	client := ca.ClientCert(t, &key.PublicKey, "node", time.Now().Add(-time.Minute), time.Now().Add(time.Hour))
	srv := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if len(r.TLS.PeerCertificates) == 0 || !r.TLS.PeerCertificates[0].Equal(client) {
			w.WriteHeader(http.StatusForbidden)
			return
		}
		w.WriteHeader(http.StatusNoContent)
	}))
	srv.TLS = &tls.Config{
		Certificates: []tls.Certificate{ca.ServerCert(t, "127.0.0.1")},
		ClientAuth:   tls.RequireAndVerifyClientCert,
		ClientCAs:    ca.Pool(),
	}
	srv.StartTLS()
	defer srv.Close()
	cfg := ChannelConfig("127.0.0.1", ca.Cert, func() (*tls.Certificate, error) {
		return &tls.Certificate{Certificate: [][]byte{client.Raw}, PrivateKey: key}, nil
	})
	c := &http.Client{Transport: &http.Transport{TLSClientConfig: cfg}}
	resp, err := c.Get(srv.URL)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusNoContent {
		t.Fatalf("status %d", resp.StatusCode)
	}

	// Another CA's server is refused even though it is a valid TLS server.
	other := testpki.NewCA(t)
	srv2, _ := pinServer(t, other.ServerCert(t, "127.0.0.1"))
	if err := get(srv2, cfg); err == nil {
		t.Fatal("expected verification error")
	}
}
