package backoff

import (
	"testing"
	"time"
)

func TestCeilingGrowsAndCaps(t *testing.T) {
	b := New(time.Second, 60*time.Second)
	b.Rand = func() float64 { return 0.999999 }
	want := []time.Duration{1, 2, 4, 8, 16, 32, 60, 60, 60}
	for i, w := range want {
		if c := b.Ceiling(); c != w*time.Second {
			t.Fatalf("attempt %d: ceiling %v, want %v", i, c, w*time.Second)
		}
		d := b.Next()
		if d < 0 || d > w*time.Second {
			t.Fatalf("attempt %d: delay %v out of [0, %v]", i, d, w*time.Second)
		}
	}
}

func TestBoundsWithRealRandom(t *testing.T) {
	b := New(time.Second, 60*time.Second)
	for i := 0; i < 10000; i++ {
		if d := b.Next(); d < 0 || d > 60*time.Second {
			t.Fatalf("delay %v out of bounds", d)
		}
	}
	if b.Ceiling() != 60*time.Second {
		t.Fatal("ceiling should stay at max")
	}
}

func TestFullJitterLowerBound(t *testing.T) {
	b := New(time.Second, 60*time.Second)
	b.Rand = func() float64 { return 0 }
	for i := 0; i < 10; i++ {
		if d := b.Next(); d != 0 {
			t.Fatalf("full jitter allows 0, got %v", d)
		}
	}
}

func TestReset(t *testing.T) {
	b := New(time.Second, 60*time.Second)
	for i := 0; i < 20; i++ {
		b.Next()
	}
	b.Reset()
	if b.Ceiling() != time.Second {
		t.Fatalf("ceiling after reset %v", b.Ceiling())
	}
	b.Rand = func() float64 { return 0.5 }
	if d := b.Next(); d != 500*time.Millisecond {
		t.Fatalf("delay after reset %v", d)
	}
}
