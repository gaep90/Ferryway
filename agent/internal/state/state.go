// Package state keeps the agent's identity in its state directory.
//
// Files (all written atomically, see WriteFileAtomic):
//
//	ca.pem         central CA certificate, saved after the pin check
//	key.pem        ECDSA P-256 private key of the node (0600, never leaves the node)
//	cert.pem       node certificate issued by the central CA
//	node.json      node id and enrolment time
//	next-*.pem     renewed key/certificate being installed (crash recovery)
//	prev-*.pem     previous key/certificate, kept until the central accepts the renewed one
//
// The node is enrolled when cert.pem exists; it is written last.
package state

import (
	"crypto/ecdsa"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io/fs"
	"os"
	"path/filepath"
	"time"
)

const (
	fileCA       = "ca.pem"
	fileKey      = "key.pem"
	fileCert     = "cert.pem"
	fileNode     = "node.json"
	fileNextKey  = "next-key.pem"
	fileNextCert = "next-cert.pem"
	filePrevKey  = "prev-key.pem"
	filePrevCert = "prev-cert.pem"

	permSecret = 0o600
	permPublic = 0o644
)

// ErrNotEnrolled is returned by LoadIdentity when the state dir holds no certificate.
var ErrNotEnrolled = errors.New("node not enrolled")

// Node is the content of node.json.
type Node struct {
	NodeID     string    `json:"node_id"`
	EnrolledAt time.Time `json:"enrolled_at"`
}

// Identity is everything the agent needs to open the channel.
type Identity struct {
	NodeID  string
	Key     *ecdsa.PrivateKey
	Cert    *x509.Certificate
	CertPEM []byte
	CA      *x509.Certificate
	// Unconfirmed is true after a renewal until the central accepted the new
	// certificate on a connection (the previous one is still kept).
	Unconfirmed bool
}

// TLSCertificate returns the client certificate for a TLS handshake.
func (id *Identity) TLSCertificate() tls.Certificate {
	return tls.Certificate{Certificate: [][]byte{id.Cert.Raw}, PrivateKey: id.Key, Leaf: id.Cert}
}

// Store is the state directory.
type Store struct{ dir string }

// Open creates dir if needed (0700), checks that it is writable and completes
// a renewal interrupted by a crash.
func Open(dir string) (*Store, error) {
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return nil, fmt.Errorf("state dir: %w", err)
	}
	// The root of a fresh Docker named volume was seen as 0755 (Engine 29.10):
	// tighten it. Key files are 0600 anyway.
	if err := os.Chmod(dir, 0o700); err != nil {
		return nil, fmt.Errorf("state dir permissions: %w", err)
	}
	s := &Store{dir: dir}
	probe := s.path(".write-probe")
	if err := WriteFileAtomic(probe, nil, permSecret); err != nil {
		return nil, fmt.Errorf("state dir %s is not writable: %w", dir, err)
	}
	_ = os.Remove(probe)
	if err := s.recoverInstall(); err != nil {
		return nil, err
	}
	return s, nil
}

// Dir returns the state directory.
func (s *Store) Dir() string { return s.dir }

func (s *Store) path(name string) string { return filepath.Join(s.dir, name) }

func (s *Store) exists(name string) bool {
	_, err := os.Stat(s.path(name))
	return err == nil
}

// Enrolled reports whether a node certificate is stored.
func (s *Store) Enrolled() bool { return s.exists(fileCert) && s.exists(fileNode) }

// SaveCA stores the central CA certificate.
func (s *Store) SaveCA(ca *x509.Certificate) error {
	return WriteFileAtomic(s.path(fileCA), encodeCert(ca.Raw), permPublic)
}

// LoadCA reads the stored central CA certificate.
func (s *Store) LoadCA() (*x509.Certificate, error) {
	b, err := os.ReadFile(s.path(fileCA))
	if err != nil {
		return nil, err
	}
	return ParseCertPEM(b)
}

// SaveKey stores the node private key (0600).
func (s *Store) SaveKey(key *ecdsa.PrivateKey) error {
	b, err := EncodeKey(key)
	if err != nil {
		return err
	}
	return WriteFileAtomic(s.path(fileKey), b, permSecret)
}

// LoadKey reads the node private key; the error wraps fs.ErrNotExist when there is none.
func (s *Store) LoadKey() (*ecdsa.PrivateKey, error) {
	b, err := os.ReadFile(s.path(fileKey))
	if err != nil {
		return nil, err
	}
	return ParseKey(b)
}

// SaveEnrolment stores the node id and the certificate issued at enrolment.
// The certificate is written last: from then on the node counts as enrolled.
func (s *Store) SaveEnrolment(nodeID string, certPEM []byte, now time.Time) error {
	nb, err := json.Marshal(Node{NodeID: nodeID, EnrolledAt: now.UTC()})
	if err != nil {
		return err
	}
	if err := WriteFileAtomic(s.path(fileNode), nb, permPublic); err != nil {
		return err
	}
	return WriteFileAtomic(s.path(fileCert), certPEM, permPublic)
}

// LoadIdentity reads and cross-checks CA, key, certificate and node id.
func (s *Store) LoadIdentity() (*Identity, error) {
	if !s.Enrolled() {
		return nil, ErrNotEnrolled
	}
	ca, err := s.LoadCA()
	if err != nil {
		return nil, fmt.Errorf("read CA certificate: %w", err)
	}
	nb, err := os.ReadFile(s.path(fileNode))
	if err != nil {
		return nil, err
	}
	var node Node
	if err := json.Unmarshal(nb, &node); err != nil || node.NodeID == "" {
		return nil, errors.New("node.json is invalid")
	}
	key, cert, certPEM, err := s.loadPair(fileKey, fileCert)
	if err != nil {
		return nil, err
	}
	if err := CheckIssuedBy(cert, ca); err != nil {
		return nil, err
	}
	return &Identity{
		NodeID: node.NodeID, Key: key, Cert: cert, CertPEM: certPEM, CA: ca,
		Unconfirmed: s.exists(filePrevCert),
	}, nil
}

func (s *Store) loadPair(keyName, certName string) (*ecdsa.PrivateKey, *x509.Certificate, []byte, error) {
	kb, err := os.ReadFile(s.path(keyName))
	if err != nil {
		return nil, nil, nil, fmt.Errorf("read private key: %w", err)
	}
	key, err := ParseKey(kb)
	if err != nil {
		return nil, nil, nil, err
	}
	cb, err := os.ReadFile(s.path(certName))
	if err != nil {
		return nil, nil, nil, fmt.Errorf("read certificate: %w", err)
	}
	cert, err := ParseCertPEM(cb)
	if err != nil {
		return nil, nil, nil, err
	}
	if !KeyMatches(key, cert) {
		return nil, nil, nil, errors.New("stored certificate does not match the stored private key")
	}
	return key, cert, cb, nil
}

// InstallRenewal replaces key and certificate with a renewed pair. The current
// pair is first kept as prev-*, then the new pair is written as next-* and
// renamed into place; Open finishes the job if the process dies half way.
func (s *Store) InstallRenewal(key *ecdsa.PrivateKey, certPEM []byte) error {
	cert, err := ParseCertPEM(certPEM)
	if err != nil {
		return err
	}
	if !KeyMatches(key, cert) {
		return errors.New("renewed certificate does not match the renewal key")
	}
	kb, err := EncodeKey(key)
	if err != nil {
		return err
	}
	// Keep the pair the central currently trusts. If prev-* already exists the
	// current pair was never confirmed: keep the older, confirmed one.
	if !s.exists(filePrevCert) {
		if err := s.copyFile(fileKey, filePrevKey, permSecret); err != nil {
			return err
		}
		if err := s.copyFile(fileCert, filePrevCert, permPublic); err != nil {
			return err
		}
	}
	if err := WriteFileAtomic(s.path(fileNextKey), kb, permSecret); err != nil {
		return err
	}
	if err := WriteFileAtomic(s.path(fileNextCert), certPEM, permPublic); err != nil {
		return err
	}
	return s.recoverInstall()
}

// recoverInstall moves a complete next-* pair into place and drops leftovers.
// Order of writes in InstallRenewal: next-key, next-cert, then rename key, rename
// cert. So next-cert existing means next-key was complete (or already renamed).
func (s *Store) recoverInstall() error {
	if !s.exists(fileNextCert) {
		if s.exists(fileNextKey) {
			return removeIfExists(s.path(fileNextKey))
		}
		return nil
	}
	if s.exists(fileNextKey) {
		if err := os.Rename(s.path(fileNextKey), s.path(fileKey)); err != nil {
			return fmt.Errorf("install renewed key: %w", err)
		}
	}
	if _, _, _, err := s.loadPair(fileKey, fileNextCert); err != nil {
		// Not a matching pair: the renewal is lost, the current pair stays.
		if rmErr := removeIfExists(s.path(fileNextCert)); rmErr != nil {
			return rmErr
		}
		return syncDir(s.dir)
	}
	if err := os.Rename(s.path(fileNextCert), s.path(fileCert)); err != nil {
		return fmt.Errorf("install renewed certificate: %w", err)
	}
	return syncDir(s.dir)
}

// ConfirmCurrent drops the previous pair once the central accepted the current one.
func (s *Store) ConfirmCurrent() error {
	if err := removeIfExists(s.path(filePrevKey)); err != nil {
		return err
	}
	if err := removeIfExists(s.path(filePrevCert)); err != nil {
		return err
	}
	return syncDir(s.dir)
}

// RollBack restores the previous pair after the central refused an unconfirmed
// renewed certificate. It returns false when there is no usable previous pair.
func (s *Store) RollBack() (bool, error) {
	if !s.exists(filePrevCert) {
		return false, nil
	}
	key, _, certPEM, err := s.loadPair(filePrevKey, filePrevCert)
	if err != nil {
		return false, s.ConfirmCurrent() // unusable leftovers
	}
	kb, err := EncodeKey(key)
	if err != nil {
		return false, err
	}
	if err := WriteFileAtomic(s.path(fileNextKey), kb, permSecret); err != nil {
		return false, err
	}
	if err := WriteFileAtomic(s.path(fileNextCert), certPEM, permPublic); err != nil {
		return false, err
	}
	if err := s.recoverInstall(); err != nil {
		return false, err
	}
	return true, s.ConfirmCurrent()
}

func (s *Store) copyFile(from, to string, perm os.FileMode) error {
	b, err := os.ReadFile(s.path(from))
	if err != nil {
		return err
	}
	return WriteFileAtomic(s.path(to), b, perm)
}

func removeIfExists(p string) error {
	if err := os.Remove(p); err != nil && !errors.Is(err, fs.ErrNotExist) {
		return err
	}
	return nil
}

// ---------------------------------------------------------------- PEM helpers

func encodeCert(der []byte) []byte {
	return pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})
}

// EncodeCertPEM returns the PEM form of a certificate.
func EncodeCertPEM(c *x509.Certificate) []byte { return encodeCert(c.Raw) }

// ParseCertPEM parses the first CERTIFICATE block of b.
func ParseCertPEM(b []byte) (*x509.Certificate, error) {
	for {
		var blk *pem.Block
		blk, b = pem.Decode(b)
		if blk == nil {
			return nil, errors.New("no certificate found in PEM data")
		}
		if blk.Type == "CERTIFICATE" {
			c, err := x509.ParseCertificate(blk.Bytes)
			if err != nil {
				return nil, errors.New("invalid certificate")
			}
			return c, nil
		}
	}
}

// EncodeKey returns the PKCS#8 PEM form of key.
func EncodeKey(key *ecdsa.PrivateKey) ([]byte, error) {
	der, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		return nil, errors.New("encode private key")
	}
	return pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: der}), nil
}

// ParseKey parses a PKCS#8 PEM ECDSA key. Errors never include key material.
func ParseKey(b []byte) (*ecdsa.PrivateKey, error) {
	blk, _ := pem.Decode(b)
	if blk == nil || blk.Type != "PRIVATE KEY" {
		return nil, errors.New("stored private key is not a PKCS#8 PEM block")
	}
	k, err := x509.ParsePKCS8PrivateKey(blk.Bytes)
	if err != nil {
		return nil, errors.New("stored private key cannot be parsed")
	}
	ek, ok := k.(*ecdsa.PrivateKey)
	if !ok {
		return nil, errors.New("stored private key is not ECDSA")
	}
	return ek, nil
}

// KeyMatches reports whether cert carries the public half of key.
func KeyMatches(key *ecdsa.PrivateKey, cert *x509.Certificate) bool {
	pub, ok := cert.PublicKey.(*ecdsa.PublicKey)
	return ok && pub.Equal(&key.PublicKey)
}

// CheckIssuedBy verifies that cert is a client certificate signed by ca. Validity
// dates are not checked here (the central decides about expired certificates).
func CheckIssuedBy(cert, ca *x509.Certificate) error {
	pool := x509.NewCertPool()
	pool.AddCert(ca)
	at := cert.NotBefore
	if ca.NotBefore.After(at) {
		at = ca.NotBefore
	}
	_, err := cert.Verify(x509.VerifyOptions{
		Roots:       pool,
		CurrentTime: at.Add(time.Second),
		KeyUsages:   []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth},
	})
	if err != nil {
		return fmt.Errorf("certificate is not a client certificate of the central CA: %w", err)
	}
	return nil
}
