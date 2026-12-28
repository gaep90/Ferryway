//go:build !linux

package migration

import (
	"errors"
	"net/netip"
	"time"
)

func probeARP([]netip.Addr, int, time.Duration, time.Duration) (map[netip.Addr]string, error) {
	return nil, errors.New("unsupported")
}
