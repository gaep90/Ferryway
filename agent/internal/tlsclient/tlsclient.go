// Package tlsclient builds the TLS configurations the agent uses towards the
// central agent endpoint: one pinned to the CA fingerprint for enrolment, one
// trusting only the stored CA and presenting the node certificate for the channel.
// System roots are never used.
package tlsclient

import (
	"bytes"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"errors"
	"fmt"
)

// ErrPinMismatch means no certificate in the presented chain matches the pinned fingerprint.
var ErrPinMismatch = errors.New("the central did not present the CA certificate with the expected fingerprint")

// Fingerprint is the SHA-256 of a certificate's DER encoding.
func Fingerprint(c *x509.Certificate) []byte {
	s := sha256.Sum256(c.Raw)
	return s[:]
}

// VerifyPinned checks a presented chain against a CA fingerprint pin:
// the chain must contain a CA certificate whose SHA-256 equals pin, and the
// leaf must chain to that CA and be valid for serverName (DNS name or IP).
// It returns the pinned CA certificate.
func VerifyPinned(chain []*x509.Certificate, serverName string, pin []byte) (*x509.Certificate, error) {
	if len(chain) == 0 {
		return nil, errors.New("the central presented no certificate")
	}
	if len(pin) != sha256.Size {
		return nil, errors.New("invalid CA fingerprint pin")
	}
	var ca *x509.Certificate
	for _, c := range chain {
		if bytes.Equal(Fingerprint(c), pin) {
			ca = c
			break
		}
	}
	if ca == nil {
		return nil, ErrPinMismatch
	}
	if !ca.IsCA || !ca.BasicConstraintsValid {
		return nil, errors.New("the pinned certificate is not a CA certificate")
	}
	roots := x509.NewCertPool()
	roots.AddCert(ca)
	if err := verifyLeaf(chain, roots, serverName); err != nil {
		return nil, err
	}
	return ca, nil
}

func verifyLeaf(chain []*x509.Certificate, roots *x509.CertPool, serverName string) error {
	inter := x509.NewCertPool()
	for _, c := range chain[1:] {
		inter.AddCert(c)
	}
	_, err := chain[0].Verify(x509.VerifyOptions{
		Roots:         roots,
		Intermediates: inter,
		DNSName:       serverName,
		KeyUsages:     []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
	})
	if err != nil {
		return fmt.Errorf("central certificate rejected: %w", err)
	}
	return nil
}

// PinnedConfig returns a client TLS config that accepts the server only if
// VerifyPinned passes. onCA, if not nil, receives the pinned CA after a
// successful check. No client certificate is presented.
//
// InsecureSkipVerify only disables Go's built-in verification against system
// roots; VerifyConnection runs on every handshake, resumed ones included
// (crypto/tls docs, Config.VerifyConnection), and replaces it. No application
// data is sent before the handshake, and thus this check, completes.
func PinnedConfig(serverName string, pin []byte, onCA func(*x509.Certificate)) *tls.Config {
	pin = bytes.Clone(pin)
	return &tls.Config{
		MinVersion:         tls.VersionTLS12,
		ServerName:         serverName,
		InsecureSkipVerify: true, //nolint:gosec // replaced by VerifyConnection below
		VerifyConnection: func(cs tls.ConnectionState) error {
			ca, err := VerifyPinned(cs.PeerCertificates, serverName, pin)
			if err != nil {
				return err
			}
			if onCA != nil {
				onCA(ca)
			}
			return nil
		},
	}
}

// ChannelConfig returns a client TLS config that trusts only ca and presents
// the certificate returned by getCert.
func ChannelConfig(serverName string, ca *x509.Certificate, getCert func() (*tls.Certificate, error)) *tls.Config {
	roots := x509.NewCertPool()
	roots.AddCert(ca)
	return &tls.Config{
		MinVersion: tls.VersionTLS12,
		ServerName: serverName,
		RootCAs:    roots,
		GetClientCertificate: func(*tls.CertificateRequestInfo) (*tls.Certificate, error) {
			return getCert()
		},
	}
}
