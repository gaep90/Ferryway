package channel

import (
	"crypto/ecdsa"
	"crypto/x509"
	"errors"
	"math/big"
	"strings"
	"time"
)

// RenewAt returns the moment renewal starts: two thirds of the certificate lifetime.
func RenewAt(cert *x509.Certificate) time.Time {
	life := cert.NotAfter.Sub(cert.NotBefore)
	return cert.NotBefore.Add(life / 3 * 2)
}

// nextRenewal returns when the next renewal request is due, given the last
// request sent (zero if none) and the retry interval.
func nextRenewal(cert *x509.Certificate, lastRequest time.Time, retry time.Duration) time.Time {
	at := RenewAt(cert)
	if !lastRequest.IsZero() && lastRequest.Add(retry).After(at) {
		at = lastRequest.Add(retry)
	}
	return at
}

// sameSerial compares a hex serial sent by the central with a certificate serial.
func sameSerial(hexSerial string, cert *x509.Certificate) bool {
	s := strings.TrimPrefix(strings.ToLower(strings.ReplaceAll(hexSerial, ":", "")), "0x")
	n, ok := new(big.Int).SetString(s, 16)
	return ok && n.Cmp(cert.SerialNumber) == 0
}

// SerialHex formats a certificate serial as lower-case hex.
func SerialHex(cert *x509.Certificate) string { return cert.SerialNumber.Text(16) }

// pendingRenewal is the key generated for an outstanding renewal request.
type pendingRenewal struct {
	key    *ecdsa.PrivateKey
	sentAt time.Time
}

var errNoPendingRenewal = errors.New("new certificate received without a pending renewal request")
