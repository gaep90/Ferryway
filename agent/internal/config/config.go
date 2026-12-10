// Package config reads the agent configuration from environment variables and flags.
//
// The enrolment token is a secret: it is held in a Secret value that never
// prints its content, so it cannot reach a log line by accident.
package config

import (
	"encoding/hex"
	"errors"
	"flag"
	"fmt"
	"log/slog"
	"net"
	"net/url"
	"strings"
)

// Environment variable names. The enrolment command shown by the central sets
// the first three; the others are optional.
const (
	EnvCentralURL    = "FERRYWAY_CENTRAL_URL"
	EnvEnrollToken   = "FERRYWAY_ENROLL_TOKEN"
	EnvCAFingerprint = "FERRYWAY_CA_FINGERPRINT"
	EnvNodeName      = "FERRYWAY_NODE_NAME"
	EnvStateDir      = "FERRYWAY_STATE_DIR"
	EnvLogLevel      = "FERRYWAY_LOG_LEVEL"
)

// DefaultStateDir is the mount point of the agent's state volume.
const DefaultStateDir = "/state"

// Secret holds a sensitive string. Its String, GoString and LogValue methods
// never reveal the content; use Reveal where the value is really needed.
type Secret struct{ v string }

// NewSecret wraps s.
func NewSecret(s string) Secret { return Secret{v: s} }

// Reveal returns the secret value.
func (s Secret) Reveal() string { return s.v }

// Empty reports whether no value is set.
func (s Secret) Empty() bool { return s.v == "" }

func (s Secret) String() string { return redacted(s.v) }

// GoString keeps %#v from printing the value.
func (s Secret) GoString() string { return redacted(s.v) }

// LogValue keeps slog from printing the value.
func (s Secret) LogValue() slog.Value { return slog.StringValue(redacted(s.v)) }

// MarshalText keeps encoders from printing the value.
func (s Secret) MarshalText() ([]byte, error) { return []byte(redacted(s.v)), nil }

func redacted(v string) string {
	if v == "" {
		return ""
	}
	return "[redacted]"
}

// Config is the validated agent configuration.
type Config struct {
	// CentralURL is the agent endpoint of the central, e.g. https://central.example.test:8443.
	CentralURL *url.URL
	// EnrollToken is used only when the state dir holds no certificate.
	EnrollToken Secret
	// CAFingerprint is the SHA-256 of the central CA certificate (DER), nil if not given.
	CAFingerprint []byte
	// NodeName overrides the name reported to the central (default: Docker host name).
	NodeName string
	StateDir string
	LogLevel slog.Level
	// ShowVersion asks main to print the version and exit.
	ShowVersion bool
}

// ServerName returns the host name (or IP) the central certificate must match.
func (c *Config) ServerName() string { return c.CentralURL.Hostname() }

// Endpoint returns the absolute URL of path on the central agent endpoint.
func (c *Config) Endpoint(path string) string {
	u := *c.CentralURL
	u.Path = strings.TrimSuffix(u.Path, "/") + path
	return u.String()
}

// ChannelURL returns the WebSocket URL of the agent channel.
func (c *Config) ChannelURL() string {
	u := *c.CentralURL
	u.Scheme = "wss"
	u.Path = strings.TrimSuffix(u.Path, "/") + "/agent/v1/channel"
	return u.String()
}

// Load parses args (without the program name) and reads the environment through getenv.
// Flags take precedence over environment variables. The token has no flag on purpose:
// command-line arguments are visible to every process on the host.
func Load(args []string, getenv func(string) string) (*Config, error) {
	fs := flag.NewFlagSet("ferryway-agent", flag.ContinueOnError)
	centralURL := fs.String("central-url", getenv(EnvCentralURL), "agent endpoint of the central (env "+EnvCentralURL+")")
	fingerprint := fs.String("ca-fingerprint", getenv(EnvCAFingerprint), "SHA-256 of the central CA certificate, hex (env "+EnvCAFingerprint+")")
	nodeName := fs.String("node-name", getenv(EnvNodeName), "node name reported to the central (env "+EnvNodeName+")")
	stateDir := fs.String("state-dir", orDefault(getenv(EnvStateDir), DefaultStateDir), "state directory (env "+EnvStateDir+")")
	logLevel := fs.String("log-level", orDefault(getenv(EnvLogLevel), "info"), "debug | info | warn | error (env "+EnvLogLevel+")")
	showVersion := fs.Bool("version", false, "print version and exit")
	if err := fs.Parse(args); err != nil {
		return nil, err
	}
	if fs.NArg() > 0 {
		return nil, fmt.Errorf("unexpected arguments: %d", fs.NArg())
	}
	cfg := &Config{
		EnrollToken: NewSecret(strings.TrimSpace(getenv(EnvEnrollToken))),
		NodeName:    strings.TrimSpace(*nodeName),
		StateDir:    *stateDir,
		ShowVersion: *showVersion,
	}
	if cfg.ShowVersion {
		return cfg, nil
	}
	if err := cfg.LogLevel.UnmarshalText([]byte(*logLevel)); err != nil {
		return nil, fmt.Errorf("invalid log level %q", *logLevel)
	}
	u, err := ParseCentralURL(*centralURL)
	if err != nil {
		return nil, err
	}
	cfg.CentralURL = u
	if strings.TrimSpace(*fingerprint) != "" {
		fp, err := ParseFingerprint(*fingerprint)
		if err != nil {
			return nil, err
		}
		cfg.CAFingerprint = fp
	}
	if cfg.StateDir == "" {
		return nil, errors.New("state dir must not be empty")
	}
	return cfg, nil
}

// ParseCentralURL accepts an https URL with a host and an optional port (no path).
func ParseCentralURL(s string) (*url.URL, error) {
	s = strings.TrimSpace(s)
	if s == "" {
		return nil, fmt.Errorf("central URL is required (%s)", EnvCentralURL)
	}
	u, err := url.Parse(s)
	if err != nil {
		return nil, errors.New("central URL is not a valid URL")
	}
	if u.Scheme != "https" {
		return nil, errors.New("central URL must use https")
	}
	if u.Hostname() == "" || u.User != nil || u.RawQuery != "" || u.Fragment != "" {
		return nil, errors.New("central URL must be https://host[:port] without credentials, query or fragment")
	}
	// The agent port is served by the central's own proxy, published directly, which routes
	// only /agent/v1/* (docs/dev/stage3-design.md, "Topology"): a path prefix can never work.
	if u.Path != "" && u.Path != "/" {
		return nil, errors.New("central URL must be https://host[:port] without a path (the agent port of the central)")
	}
	if p := u.Port(); p != "" {
		if _, err := net.LookupPort("tcp", p); err != nil {
			return nil, errors.New("central URL has an invalid port")
		}
	}
	return u, nil
}

// ParseFingerprint parses a SHA-256 fingerprint written as hex, with or without colons.
func ParseFingerprint(s string) ([]byte, error) {
	clean := strings.ToLower(strings.ReplaceAll(strings.TrimSpace(s), ":", ""))
	b, err := hex.DecodeString(clean)
	if err != nil || len(b) != 32 {
		return nil, errors.New("CA fingerprint must be a SHA-256 in hex (64 digits, colons optional)")
	}
	return b, nil
}

func orDefault(v, def string) string {
	if v == "" {
		return def
	}
	return v
}
