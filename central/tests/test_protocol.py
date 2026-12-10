from ferryway_central.protocol.gen.ferryway.agent.v1 import channel_pb2


def test_frame_round_trip() -> None:
    hello = channel_pb2.Hello(
        agent_version="1.2.3", protocol_versions=[1], node_name="node-example"
    )
    frame = channel_pb2.Frame(hello=hello)
    decoded = channel_pb2.Frame.FromString(frame.SerializeToString())
    assert decoded.WhichOneof("body") == "hello"
    assert decoded.hello.node_name == "node-example"
