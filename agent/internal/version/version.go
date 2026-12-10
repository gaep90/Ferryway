// Package version holds the agent build version and protocol versions.
package version

// Version is set at build time with -ldflags "-X ferryway/agent/internal/version.Version=...".
var Version = "0.0.0-dev"

// ProtocolVersions lists the channel protocol versions this agent speaks, newest first.
var ProtocolVersions = []uint32{1}
