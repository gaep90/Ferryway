package state

import (
	"bytes"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"ferryway/agent/internal/testpki"
)

const nodeID = "0190c0de-0000-7000-8000-000000000001"

func TestWriteFileAtomic(t *testing.T) {
	dir := t.TempDir()
	p := filepath.Join(dir, "key.pem")
	if err := WriteFileAtomic(p, []byte("old"), 0o600); err != nil {
		t.Fatal(err)
	}
	if err := WriteFileAtomic(p, []byte("new"), 0o600); err != nil {
		t.Fatal(err)
	}
	b, _ := os.ReadFile(p)
	if string(b) != "new" {
		t.Fatalf("content %q", b)
	}
	st, _ := os.Stat(p)
	if st.Mode().Perm() != 0o600 {
		t.Fatalf("mode %v", st.Mode())
	}
	entries, _ := os.ReadDir(dir)
	if len(entries) != 1 {
		t.Fatalf("temp files left behind: %v", entries)
	}
}

// A failed rename leaves no temporary file behind.
func TestWriteFileAtomicFailureCleansUp(t *testing.T) {
	dir := t.TempDir()
	// A non-empty directory in the way makes the rename fail.
	target := filepath.Join(dir, "sub")
	if err := os.Mkdir(target, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(target, "x"), nil, 0o600); err != nil {
		t.Fatal(err)
	}
	if err := WriteFileAtomic(target, []byte("new"), 0o644); err == nil {
		t.Fatal("expected rename error")
	}
	entries, _ := os.ReadDir(dir)
	for _, e := range entries {
		if strings.Contains(e.Name(), ".tmp-") {
			t.Fatalf("temp file left behind: %s", e.Name())
		}
	}
}

func enrolled(t *testing.T) (*Store, *testpki.CA) {
	t.Helper()
	s, err := Open(filepath.Join(t.TempDir(), "state"))
	if err != nil {
		t.Fatal(err)
	}
	ca := testpki.NewCA(t)
	key := testpki.NewKey(t)
	cert := ca.ClientCert(t, &key.PublicKey, nodeID, time.Now().Add(-time.Hour), time.Now().Add(time.Hour))
	if err := s.SaveCA(ca.Cert); err != nil {
		t.Fatal(err)
	}
	if err := s.SaveKey(key); err != nil {
		t.Fatal(err)
	}
	if s.Enrolled() {
		t.Fatal("enrolled before the certificate is saved")
	}
	if err := s.SaveEnrolment(nodeID, testpki.CertPEM(cert), time.Now()); err != nil {
		t.Fatal(err)
	}
	return s, ca
}

func TestEnrolmentRoundTrip(t *testing.T) {
	s, ca := enrolled(t)
	id, err := s.LoadIdentity()
	if err != nil {
		t.Fatal(err)
	}
	if id.NodeID != nodeID || !id.CA.Equal(ca.Cert) || id.Unconfirmed {
		t.Fatalf("identity %+v", id)
	}
	st, _ := os.Stat(filepath.Join(s.Dir(), "key.pem"))
	if st.Mode().Perm() != 0o600 {
		t.Fatalf("key mode %v", st.Mode())
	}
}

func TestNotEnrolled(t *testing.T) {
	s, err := Open(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.LoadIdentity(); !errors.Is(err, ErrNotEnrolled) {
		t.Fatalf("err %v", err)
	}
}

func TestMismatchedKeyRejected(t *testing.T) {
	s, _ := enrolled(t)
	if err := s.SaveKey(testpki.NewKey(t)); err != nil {
		t.Fatal(err)
	}
	if _, err := s.LoadIdentity(); err == nil {
		t.Fatal("expected mismatch error")
	}
}

func TestRenewalInstallConfirm(t *testing.T) {
	s, ca := enrolled(t)
	old, _ := s.LoadIdentity()
	key := testpki.NewKey(t)
	cert := ca.ClientCert(t, &key.PublicKey, nodeID, time.Now(), time.Now().Add(2*time.Hour))
	if err := s.InstallRenewal(key, testpki.CertPEM(cert)); err != nil {
		t.Fatal(err)
	}
	id, err := s.LoadIdentity()
	if err != nil {
		t.Fatal(err)
	}
	if !id.Cert.Equal(cert) || !id.Unconfirmed {
		t.Fatal("renewed certificate not installed as unconfirmed")
	}
	if err := s.ConfirmCurrent(); err != nil {
		t.Fatal(err)
	}
	id, _ = s.LoadIdentity()
	if id.Unconfirmed || id.Cert.Equal(old.Cert) {
		t.Fatal("confirm failed")
	}
	if ok, _ := s.RollBack(); ok {
		t.Fatal("rollback after confirm must be impossible")
	}
}

func TestRenewalRollBack(t *testing.T) {
	s, ca := enrolled(t)
	old, _ := s.LoadIdentity()
	key := testpki.NewKey(t)
	cert := ca.ClientCert(t, &key.PublicKey, nodeID, time.Now(), time.Now().Add(2*time.Hour))
	if err := s.InstallRenewal(key, testpki.CertPEM(cert)); err != nil {
		t.Fatal(err)
	}
	ok, err := s.RollBack()
	if err != nil || !ok {
		t.Fatalf("rollback: %v %v", ok, err)
	}
	id, _ := s.LoadIdentity()
	if !id.Cert.Equal(old.Cert) || id.Unconfirmed || !id.Key.Equal(old.Key) {
		t.Fatal("previous pair not restored")
	}
}

func TestRenewalRejectsWrongKey(t *testing.T) {
	s, ca := enrolled(t)
	key := testpki.NewKey(t)
	cert := ca.ClientCert(t, &key.PublicKey, nodeID, time.Now(), time.Now().Add(time.Hour))
	if err := s.InstallRenewal(testpki.NewKey(t), testpki.CertPEM(cert)); err == nil {
		t.Fatal("expected error")
	}
}

// A crash after the new key was renamed into place but before the certificate
// was: Open must finish the installation.
func TestRecoverHalfInstalledRenewal(t *testing.T) {
	s, ca := enrolled(t)
	key := testpki.NewKey(t)
	cert := ca.ClientCert(t, &key.PublicKey, nodeID, time.Now(), time.Now().Add(time.Hour))
	kb, _ := EncodeKey(key)
	must(t, WriteFileAtomic(filepath.Join(s.Dir(), fileKey), kb, 0o600))
	must(t, WriteFileAtomic(filepath.Join(s.Dir(), fileNextCert), testpki.CertPEM(cert), 0o644))
	if _, err := s.LoadIdentity(); err == nil {
		t.Fatal("half-installed state should not load before recovery")
	}
	s2, err := Open(s.Dir())
	if err != nil {
		t.Fatal(err)
	}
	id, err := s2.LoadIdentity()
	if err != nil {
		t.Fatal(err)
	}
	if !id.Cert.Equal(cert) {
		t.Fatal("renewed certificate not installed")
	}
}

// A crash before next-cert was written: the stray next-key is dropped, the old pair stays.
func TestRecoverDropsStrayNextKey(t *testing.T) {
	s, _ := enrolled(t)
	old, _ := s.LoadIdentity()
	kb, _ := EncodeKey(testpki.NewKey(t))
	must(t, WriteFileAtomic(filepath.Join(s.Dir(), fileNextKey), kb, 0o600))
	s2, err := Open(s.Dir())
	if err != nil {
		t.Fatal(err)
	}
	id, err := s2.LoadIdentity()
	if err != nil || !id.Cert.Equal(old.Cert) {
		t.Fatalf("old pair lost: %v", err)
	}
	if _, err := os.Stat(filepath.Join(s.Dir(), fileNextKey)); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("next key not removed")
	}
}

func TestParseKeyErrorHasNoKeyMaterial(t *testing.T) {
	bad := []byte("-----BEGIN PRIVATE KEY-----\nc2VjcmV0LWtleS1ieXRlcw==\n-----END PRIVATE KEY-----\n")
	_, err := ParseKey(bad)
	if err == nil || bytes.Contains([]byte(err.Error()), []byte("c2VjcmV0")) {
		t.Fatalf("unexpected error %v", err)
	}
}

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
