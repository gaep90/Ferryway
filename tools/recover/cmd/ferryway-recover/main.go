// Command ferryway-recover derives restic passwords from the master key so that a backup, or
// the catalog copy, can be opened with plain restic, without the central.
//
// The master key is read from standard input only: never from the command line (it would
// be visible in the process list and shell history) and never from a terminal (it would be
// echoed). Output is the derived value only; errors never contain key material.
package main

import (
	"errors"
	"flag"
	"fmt"
	"io"
	"os"

	"ferryway/recover/internal/keys"
)

// maxKeyInput bounds what is read from standard input; a key text is about 60 bytes.
const maxKeyInput = 4096

const usage = `Usage:
  ferryway-recover repo-password --repository <uuid> < master.key
  ferryway-recover catalog-password < master.key
  ferryway-recover portainer-backup-password --instance <uuid> < master.key

Commands:
  repo-password      print the restic password of a stack repository (folder repos/<uuid>), or
                     of the backups of a Portainer instance (folder portainer/<uuid>)
  catalog-password   print the restic password of the catalog repository (folder catalog)
  portainer-backup-password
                     print the password of a Portainer configuration archive, which Portainer
                     asks for when it is restored

The master key (text form, as written in the master key file or on the recovery sheet)
is read from standard input, which must be a file or a pipe, not a terminal.
`

func main() {
	os.Exit(run(os.Args[1:], os.Stdin, stdinIsTerminal(), os.Stdout, os.Stderr))
}

// stdinIsTerminal reports whether standard input is a character device. That covers every
// terminal (where typed input would be echoed) and also refuses devices such as /dev/null,
// which never hold a master key anyway. Standard library only, no ioctl.
func stdinIsTerminal() bool {
	info, err := os.Stdin.Stat()
	return err == nil && info.Mode()&os.ModeCharDevice != 0
}

// run executes the command line and returns the process exit code:
// 0 success, 1 failure, 2 usage error.
func run(args []string, stdin io.Reader, stdinTTY bool, stdout, stderr io.Writer) int {
	if len(args) == 0 {
		fmt.Fprint(stderr, usage)
		return 2
	}
	switch args[0] {
	case "repo-password":
		return idPassword(args[0], "repository", keys.RepositoryPassword, args[1:], stdin, stdinTTY, stdout, stderr)
	case "portainer-backup-password":
		return idPassword(args[0], "instance", keys.PortainerBackupPassword, args[1:], stdin, stdinTTY, stdout, stderr)
	case "catalog-password":
		return catalogPassword(args[1:], stdin, stdinTTY, stdout, stderr)
	case "help", "-h", "-help", "--help":
		fmt.Fprint(stdout, usage)
		return 0
	default:
		// The unknown word is not echoed: it could be a master key pasted by mistake.
		fmt.Fprintf(stderr, "ferryway-recover: unknown command\n\n%s", usage)
		return 2
	}
}

// idPassword runs a command that prints the password derived for the UUID given with --option.
func idPassword(command, option string, derive func([]byte, string) (string, error), args []string, stdin io.Reader, stdinTTY bool, stdout, stderr io.Writer) int {
	fs := flag.NewFlagSet(command, flag.ContinueOnError)
	// The flag package quotes offending arguments in its errors; keep it silent so that a
	// master key pasted on the command line by mistake is never echoed back.
	fs.SetOutput(io.Discard)
	id := fs.String(option, "", "")
	if err := fs.Parse(args); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			fmt.Fprint(stdout, usage)
			return 0
		}
		fmt.Fprintf(stderr, "ferryway-recover: invalid arguments\n\n%s", usage)
		return 2
	}
	if fs.NArg() > 0 {
		// Never echo stray arguments: a user may have pasted the master key there.
		fmt.Fprintln(stderr, "ferryway-recover: unexpected arguments; the master key is read from standard input only")
		return 2
	}
	if *id == "" {
		fmt.Fprintf(stderr, "ferryway-recover: --%s is required\n", option)
		return 2
	}
	if _, err := keys.NormalizeRepositoryID(*id); err != nil {
		fmt.Fprintf(stderr, "ferryway-recover: invalid %s id: expected a UUID such as 01890a5d-ac96-774b-bcce-b302099a8057\n", option)
		return 2
	}
	if stdinTTY {
		fmt.Fprintf(stderr, "ferryway-recover: standard input is a terminal (or another character device); pass the master key through a file or a pipe, for example: ferryway-recover %s --%s <uuid> < master.key\n", command, option)
		return 2
	}

	masterKey, err := readMasterKey(stdin)
	if err != nil {
		fmt.Fprintf(stderr, "ferryway-recover: %v\n", err)
		return 1
	}
	defer clear(masterKey)

	password, err := derive(masterKey, *id)
	if err != nil {
		fmt.Fprintf(stderr, "ferryway-recover: %v\n", err)
		return 1
	}
	if _, err := fmt.Fprintln(stdout, password); err != nil {
		fmt.Fprintln(stderr, "ferryway-recover: cannot write the password to standard output")
		return 1
	}
	return 0
}

func catalogPassword(args []string, stdin io.Reader, stdinTTY bool, stdout, stderr io.Writer) int {
	fs := flag.NewFlagSet("catalog-password", flag.ContinueOnError)
	fs.SetOutput(io.Discard) // never echo arguments: one may be a pasted master key
	if err := fs.Parse(args); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			fmt.Fprint(stdout, usage)
			return 0
		}
		fmt.Fprintf(stderr, "ferryway-recover: invalid arguments\n\n%s", usage)
		return 2
	}
	if fs.NArg() > 0 {
		fmt.Fprintln(stderr, "ferryway-recover: unexpected arguments; the master key is read from standard input only")
		return 2
	}
	if stdinTTY {
		fmt.Fprintln(stderr, "ferryway-recover: standard input is a terminal (or another character device); pass the master key through a file or a pipe, for example: ferryway-recover catalog-password < master.key")
		return 2
	}
	masterKey, err := readMasterKey(stdin)
	if err != nil {
		fmt.Fprintf(stderr, "ferryway-recover: %v\n", err)
		return 1
	}
	defer clear(masterKey)
	password, err := keys.CatalogPassword(masterKey)
	if err != nil {
		fmt.Fprintf(stderr, "ferryway-recover: %v\n", err)
		return 1
	}
	if _, err := fmt.Fprintln(stdout, password); err != nil {
		fmt.Fprintln(stderr, "ferryway-recover: cannot write the password to standard output")
		return 1
	}
	return 0
}

// readMasterKey reads and parses the master key text from r. Errors never contain the input.
func readMasterKey(r io.Reader) ([]byte, error) {
	buf, err := io.ReadAll(io.LimitReader(r, maxKeyInput+1))
	defer clear(buf)
	if err != nil {
		return nil, errors.New("cannot read the master key from standard input")
	}
	if len(buf) > maxKeyInput {
		return nil, errors.New("standard input is too large to be a master key")
	}
	if len(buf) == 0 {
		return nil, errors.New("no master key on standard input")
	}
	key, err := keys.ParseMasterKey(string(buf))
	if err != nil {
		return nil, fmt.Errorf("%w (expected 52 base32 characters, dashes and spaces ignored)", err)
	}
	return key, nil
}
