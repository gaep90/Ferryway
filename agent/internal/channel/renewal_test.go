package channel

import (
	"crypto/x509"
	"math/big"
	"testing"
	"time"
)

func certWith(nb time.Time, life time.Duration) *x509.Certificate {
	return &x509.Certificate{NotBefore: nb, NotAfter: nb.Add(life), SerialNumber: big.NewInt(0xabc)}
}

func TestRenewAtTwoThirds(t *testing.T) {
	nb := time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC)
	c := certWith(nb, 90*24*time.Hour)
	if got, want := RenewAt(c), nb.Add(60*24*time.Hour); !got.Equal(want) {
		t.Fatalf("renew at %v, want %v", got, want)
	}
	short := certWith(nb, 3*time.Minute)
	if got := RenewAt(short); !got.Equal(nb.Add(2 * time.Minute)) {
		t.Fatalf("short lifetime renew at %v", got)
	}
}

func TestNextRenewalRetriesHourly(t *testing.T) {
	nb := time.Date(2026, 1, 1, 0, 0, 0, 0, time.UTC)
	c := certWith(nb, 90*24*time.Hour)
	at := RenewAt(c)
	if got := nextRenewal(c, time.Time{}, time.Hour); !got.Equal(at) {
		t.Fatalf("first renewal %v", got)
	}
	last := at.Add(10 * time.Minute)
	if got := nextRenewal(c, last, time.Hour); !got.Equal(last.Add(time.Hour)) {
		t.Fatalf("retry %v", got)
	}
	// A request sent long ago does not delay a renewal due now.
	if got := nextRenewal(c, nb, time.Hour); !got.Equal(at) {
		t.Fatalf("old request %v", got)
	}
}

func TestSameSerial(t *testing.T) {
	c := certWith(time.Now(), time.Hour)
	for _, s := range []string{"abc", "ABC", "0abc", "0x0abc", "0a:bc"} {
		if !sameSerial(s, c) {
			t.Errorf("%q should match", s)
		}
	}
	if sameSerial("abd", c) || sameSerial("zz", c) {
		t.Error("mismatch accepted")
	}
	if SerialHex(c) != "abc" {
		t.Error("SerialHex")
	}
}
