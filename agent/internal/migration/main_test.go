//go:build !integration

package migration

import (
	"os"
	"testing"
)

// The helper runs this binary again as "image-relay" (export): the unit tests use the real one.
func TestMain(m *testing.M) {
	if len(os.Args) > 1 && os.Args[1] == RelayCommand {
		os.Exit(RelayMain(os.Args[2:], os.Stdout, os.Stderr))
	}
	os.Exit(m.Run())
}
