// Package enroll registers the node with the central using the one-time token.
//
// Contract (docs/dev/stage3-design.md, "Enrolment"):
//
//	POST /agent/v1/enroll  {token, csr_pem, node_name, agent_version,
//	                        docker_version, docker_engine_id, architecture}
//	200 -> {node_id, certificate_pem, ca_pem}
//	401 -> token unknown, used or expired (generic message); 429 -> rate limited
//
// Only 401 burns the token. A 403 comes from the central's proxy, not from the
// token check (internal port not ready, request outside /agent/v1/*): it is
// retried like any other transient failure.
//
// The node key is generated once and kept in the state dir until enrolment
// succeeds: retries and restarts reuse it. If an attempt reached the central
// but its answer was lost, the token is burnt and the central refuses the
// retry (the specification makes the token single-use); the agent then says
// that the first attempt may have succeeded.
package enroll

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"log/slog"
	"net"
	"net/http"
	"strconv"
	"time"

	"ferryway/agent/internal/backoff"
	"ferryway/agent/internal/config"
	"ferryway/agent/internal/state"
	"ferryway/agent/internal/tlsclient"
)

// Path of the enrolment endpoint on the agent port.
const Path = "/agent/v1/enroll"

const (
	requestTimeout  = 30 * time.Second
	maxResponseSize = 1 << 20
	// rateLimitDelay is used when a 429 carries no usable Retry-After.
	rateLimitDelay = 60 * time.Second
)

// ErrTokenRejected means the central refused the token (unknown, used or
// expired). The token is burnt: retrying with it is pointless.
var ErrTokenRejected = errors.New("the central rejected the enrolment token (wrong, already used or expired)")

// RetryError is a transient failure; RetryAfter is set when the central asked for a delay.
// MaybeProcessed is set when the request was sent and the central may have
// enrolled the node without the answer arriving (connection lost, 5xx, bad body).
type RetryError struct {
	Err            error
	RetryAfter     time.Duration
	MaybeProcessed bool
}

func (e *RetryError) Error() string { return e.Err.Error() }
func (e *RetryError) Unwrap() error { return e.Err }

// Facts describe the node in the enrolment request.
type Facts struct {
	NodeName       string
	AgentVersion   string
	DockerVersion  string
	DockerEngineID string
	Architecture   string
}

// Enroller performs the enrolment.
type Enroller struct {
	Endpoint   string // absolute URL of the enrolment endpoint
	ServerName string // host the central certificate must match
	Pin        []byte // SHA-256 of the central CA certificate
	Token      config.Secret
	Store      *state.Store
	Log        *slog.Logger
	// Dialer is used for the TCP connections (tests may replace it).
	Dialer *net.Dialer
	Now    func() time.Time
}

type request struct {
	Token          string `json:"token"`
	CSRPEM         string `json:"csr_pem"`
	NodeName       string `json:"node_name"`
	AgentVersion   string `json:"agent_version"`
	DockerVersion  string `json:"docker_version"`
	DockerEngineID string `json:"docker_engine_id"`
	Architecture   string `json:"architecture"`
}

type response struct {
	NodeID         string `json:"node_id"`
	CertificatePEM string `json:"certificate_pem"`
	CAPEM          string `json:"ca_pem"`
}

// Run enrols, retrying transient failures with backoff, until it succeeds,
// the token is rejected or ctx ends.
func (e *Enroller) Run(ctx context.Context, facts func() Facts) error {
	bo := backoff.New(time.Second, 60*time.Second)
	maybeEnrolled := false
	for {
		err := e.Enroll(ctx, facts())
		if errors.Is(err, ErrTokenRejected) && maybeEnrolled {
			e.Log.Error("an earlier enrolment attempt may have succeeded without its answer reaching this agent, " +
				"which burnt the token. If this node appears in the web interface, revoke and delete it there, " +
				"then add it again with a new command")
		}
		if err == nil || errors.Is(err, ErrTokenRejected) || ctx.Err() != nil {
			return err
		}
		delay := bo.Next()
		var re *RetryError
		if errors.As(err, &re) {
			maybeEnrolled = maybeEnrolled || re.MaybeProcessed
			if re.RetryAfter > delay {
				delay = re.RetryAfter
			}
		}
		e.Log.Warn("enrolment failed, retrying", "error", err.Error(), "retry_in", delay.Round(time.Millisecond).String())
		select {
		case <-ctx.Done():
			return ctx.Err()
		case <-time.After(delay):
		}
	}
}

// Enroll makes one enrolment attempt.
func (e *Enroller) Enroll(ctx context.Context, f Facts) error {
	if e.Token.Empty() {
		return errors.New("no enrolment token configured (" + config.EnvEnrollToken + ")")
	}
	// 1. Pin check on a bare TLS handshake: nothing is sent before it passes.
	ca, err := e.probeCA(ctx)
	if err != nil {
		return &RetryError{Err: err}
	}
	if err := e.Store.SaveCA(ca); err != nil {
		return err
	}
	e.Log.Info("central CA verified against the pinned fingerprint")

	// 2. Node key, kept in the state dir only; generated once and reused by later attempts.
	key, err := e.nodeKey()
	if err != nil {
		return err
	}
	csrPEM, err := NewCSR(key)
	if err != nil {
		return err
	}

	// 3. Request the certificate over a connection pinned the same way.
	body, err := json.Marshal(request{
		Token: e.Token.Reveal(), CSRPEM: string(csrPEM), NodeName: f.NodeName,
		AgentVersion: f.AgentVersion, DockerVersion: f.DockerVersion,
		DockerEngineID: f.DockerEngineID, Architecture: f.Architecture,
	})
	if err != nil {
		return err
	}
	resp, err := e.post(ctx, body)
	if err != nil {
		return &RetryError{Err: err, MaybeProcessed: true}
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, maxResponseSize))
	if err != nil {
		return &RetryError{Err: fmt.Errorf("read enrolment response: %w", err), MaybeProcessed: true}
	}
	// Response bodies are not logged: they are not needed and keep the log free of anything echoed back.
	switch {
	case resp.StatusCode == http.StatusOK:
	case resp.StatusCode == http.StatusUnauthorized:
		return ErrTokenRejected
	case resp.StatusCode == http.StatusForbidden:
		return &RetryError{Err: errors.New("enrolment request refused by the central's proxy (HTTP 403); " +
			"the token was not checked. Is the central starting, and is the agent port of the central in " + config.EnvCentralURL + "?")}
	case resp.StatusCode == http.StatusTooManyRequests:
		return &RetryError{Err: errors.New("enrolment rate limited by the central"), RetryAfter: retryAfter(resp.Header.Get("Retry-After"))}
	default:
		return &RetryError{Err: fmt.Errorf("enrolment failed with HTTP status %d", resp.StatusCode),
			MaybeProcessed: resp.StatusCode >= 500}
	}

	// 4. Check and store the result.
	var out response
	if err := json.Unmarshal(raw, &out); err != nil {
		return &RetryError{Err: errors.New("enrolment response is not valid JSON"), MaybeProcessed: true}
	}
	if err := checkResponse(&out, key, ca); err != nil {
		return &RetryError{Err: err, MaybeProcessed: true}
	}
	if err := e.Store.SaveEnrolment(out.NodeID, []byte(out.CertificatePEM), e.now()); err != nil {
		return err
	}
	e.Log.Info("node enrolled", "node_id", out.NodeID)
	return nil
}

// nodeKey returns the key of an earlier attempt, or generates and stores a new one.
func (e *Enroller) nodeKey() (*ecdsa.PrivateKey, error) {
	key, err := e.Store.LoadKey()
	if err == nil {
		return key, nil
	}
	if !errors.Is(err, fs.ErrNotExist) {
		e.Log.Warn("the stored node key cannot be read; generating a new one", "error", err.Error())
	}
	key, err = ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, err
	}
	if err := e.Store.SaveKey(key); err != nil {
		return nil, err
	}
	return key, nil
}

func checkResponse(out *response, key *ecdsa.PrivateKey, ca *x509.Certificate) error {
	if out.NodeID == "" {
		return errors.New("enrolment response has no node id")
	}
	respCA, err := state.ParseCertPEM([]byte(out.CAPEM))
	if err != nil {
		return fmt.Errorf("enrolment response CA: %w", err)
	}
	if !respCA.Equal(ca) {
		return errors.New("enrolment response CA differs from the pinned CA")
	}
	cert, err := state.ParseCertPEM([]byte(out.CertificatePEM))
	if err != nil {
		return fmt.Errorf("enrolment response certificate: %w", err)
	}
	if !state.KeyMatches(key, cert) {
		return errors.New("issued certificate does not match the node key")
	}
	return state.CheckIssuedBy(cert, ca)
}

func (e *Enroller) probeCA(ctx context.Context) (*x509.Certificate, error) {
	var ca *x509.Certificate
	d := &tls.Dialer{NetDialer: e.dialer(), Config: tlsclient.PinnedConfig(e.ServerName, e.Pin, func(c *x509.Certificate) { ca = c })}
	addr, err := hostPort(e.Endpoint)
	if err != nil {
		return nil, err
	}
	conn, err := d.DialContext(ctx, "tcp", addr)
	if err != nil {
		return nil, fmt.Errorf("TLS connection to the central: %w", err)
	}
	_ = conn.Close()
	if ca == nil {
		return nil, tlsclient.ErrPinMismatch
	}
	return ca, nil
}

func (e *Enroller) post(ctx context.Context, body []byte) (*http.Response, error) {
	tr := &http.Transport{
		DialContext:         e.dialer().DialContext,
		TLSClientConfig:     tlsclient.PinnedConfig(e.ServerName, e.Pin, nil),
		TLSHandshakeTimeout: 15 * time.Second,
		DisableKeepAlives:   true,
	}
	defer tr.CloseIdleConnections()
	c := &http.Client{Transport: tr, Timeout: requestTimeout,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, e.Endpoint, bytes.NewReader(body))
	if err != nil {
		return nil, errors.New("build enrolment request")
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json")
	resp, err := c.Do(req)
	if err != nil {
		// *url.Error repeats the URL only; the token travels in the body.
		return nil, fmt.Errorf("enrolment request: %w", err)
	}
	return resp, nil
}

func (e *Enroller) dialer() *net.Dialer {
	if e.Dialer != nil {
		return e.Dialer
	}
	return &net.Dialer{Timeout: 15 * time.Second}
}

func (e *Enroller) now() time.Time {
	if e.Now != nil {
		return e.Now()
	}
	return time.Now()
}

// NewCSR returns a PEM certificate request for key. The subject is a fixed
// placeholder: the central sets CN and SAN to the node id.
func NewCSR(key *ecdsa.PrivateKey) ([]byte, error) {
	der, err := x509.CreateCertificateRequest(rand.Reader, &x509.CertificateRequest{
		Subject: pkix.Name{CommonName: "ferryway-node"},
	}, key)
	if err != nil {
		return nil, errors.New("create certificate request")
	}
	return pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE REQUEST", Bytes: der}), nil
}

func hostPort(endpoint string) (string, error) {
	req, err := http.NewRequest(http.MethodGet, endpoint, nil)
	if err != nil {
		return "", errors.New("invalid enrolment URL")
	}
	host, port := req.URL.Hostname(), req.URL.Port()
	if port == "" {
		port = "443"
	}
	return net.JoinHostPort(host, port), nil
}

// retryAfter parses a Retry-After header in seconds (RFC 9110 §10.2.3); the
// HTTP-date form falls back to the default delay.
func retryAfter(v string) time.Duration {
	if s, err := strconv.Atoi(v); err == nil && s > 0 && s <= 3600 {
		return time.Duration(s) * time.Second
	}
	return rateLimitDelay
}
