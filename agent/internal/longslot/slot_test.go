package longslot

import "testing"

func TestSlot(t *testing.T) {
	var s Slot
	if !s.Acquire("a") || !s.Acquire("a") || s.Acquire("b") || s.Holder() != "a" {
		t.Fatal("first holder")
	}
	s.Release("b")
	if s.Holder() != "a" {
		t.Fatal("released by another id")
	}
	s.Release("a")
	if !s.Acquire("b") || s.Holder() != "b" {
		t.Fatal("not free after release")
	}
	var none *Slot
	if !none.Acquire("x") || none.Holder() != "" {
		t.Fatal("nil slot refused")
	}
	none.Release("x")
}
