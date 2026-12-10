package protocol

import (
	"testing"

	agentv1 "ferryway/agent/internal/protocol/gen/ferryway/agent/v1"
)

func TestRoundTrip(t *testing.T) {
	in := &agentv1.Frame{Body: &agentv1.Frame_Hello{Hello: &agentv1.Hello{
		AgentVersion: "1.2.3", ProtocolVersions: []uint32{1}, NodeName: "node-example",
	}}}
	b, err := Encode(in)
	if err != nil {
		t.Fatal(err)
	}
	out, err := Decode(b)
	if err != nil {
		t.Fatal(err)
	}
	if out.GetHello().GetNodeName() != "node-example" || out.GetHello().GetProtocolVersions()[0] != 1 {
		t.Fatalf("round trip mismatch: %v", out)
	}
}
