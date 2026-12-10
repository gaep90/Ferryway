// Package backoff computes reconnection delays: exponential growth with full
// jitter (each delay is uniform in [0, ceiling], the ceiling doubling from Min
// up to Max), reset by the caller after a stable connection.
package backoff

import (
	"math/rand/v2"
	"time"
)

// Backoff is not safe for concurrent use.
type Backoff struct {
	Min, Max time.Duration
	// Rand returns a float in [0, 1); math/rand/v2 by default, fixed in tests.
	Rand    func() float64
	attempt int
}

// New returns a backoff between min and max.
func New(min, max time.Duration) *Backoff {
	return &Backoff{Min: min, Max: max, Rand: rand.Float64}
}

// Ceiling returns the upper bound of the next delay.
func (b *Backoff) Ceiling() time.Duration {
	c := b.Min
	for i := 0; i < b.attempt && c < b.Max; i++ {
		c *= 2
	}
	if c > b.Max {
		c = b.Max
	}
	return c
}

// Next returns the next delay and advances the attempt counter.
func (b *Backoff) Next() time.Duration {
	c := b.Ceiling()
	if c < b.Max {
		b.attempt++
	}
	return time.Duration(b.Rand() * float64(c))
}

// Reset brings the ceiling back to Min.
func (b *Backoff) Reset() { b.attempt = 0 }
