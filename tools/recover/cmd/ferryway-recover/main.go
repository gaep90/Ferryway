// Command ferryway-recover derives repository passwords from the master key
// so that a backup can be opened with restic without the central.
// Stage 1 skeleton; implemented in stage 11.
package main

import (
	"fmt"
	"os"
)

func main() {
	fmt.Fprintln(os.Stderr, "ferryway-recover: not implemented yet")
	os.Exit(1)
}
