// Command ferryway-agent runs on each Docker node and executes the fixed
// operations requested by the Ferryway central.
package main

import (
	"flag"
	"fmt"
	"os"

	"ferryway/agent/internal/version"
)

func main() {
	showVersion := flag.Bool("version", false, "print version and exit")
	flag.Parse()
	if *showVersion {
		fmt.Println(version.Version)
		return
	}
	fmt.Fprintln(os.Stderr, "ferryway-agent: not implemented yet")
	os.Exit(1)
}
