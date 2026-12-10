// Package protocol encodes and decodes channel frames.
package protocol

import (
	"google.golang.org/protobuf/proto"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

// Encode serialises a frame for one binary WebSocket message.
func Encode(f *agentv1.Frame) ([]byte, error) { return proto.Marshal(f) }

// Decode parses one binary WebSocket message.
func Decode(b []byte) (*agentv1.Frame, error) {
	f := &agentv1.Frame{}
	if err := proto.Unmarshal(b, f); err != nil {
		return nil, err
	}
	return f, nil
}
