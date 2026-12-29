# Automatic agent updates

Phase 3. Today an agent is updated by hand: remove its container, run the command again. Here the
node replaces its own agent when the central asks, and goes back to the old one when the new one
does not connect. Status: agent, central, web and manual written.

## Points

1. **New operation `agent.update`** with the image to run. The agent takes it only when the
   repository of the image is the one it already runs (only tag or digest may change), so a central
   cannot put another program on the node through this operation.
2. **Never during work.** It goes through the node's long-operation slot, like a backup, and does not
   start while a round, a restore or a migration involves the node.
3. **Order.** The agent pulls the image first (or finds it already on the node). If that fails nothing
   else happens. Then it starts a service container from its own current image, and that container
   does the replacement: the agent cannot replace itself.
4. **Replacement.** Stop the old agent, rename it, create the new one with the same name, mounts,
   environment (without the enrolment token), labels, network and limits, start it.
5. **Proof.** The new agent writes in the state volume that the central accepted it, with its
   container ID. The service container waits three minutes for that. Then it removes the old
   container and itself.
6. **Going back.** No proof in time, or any error: the new container is removed, the old one gets its
   name back and starts. The central sees the old version return and marks the operation failed.
7. **Restart in the middle.** The service container has a restart policy and reads where it was from
   the names of the containers, so a node restarted halfway ends with one agent running, the new
   or the old one. A node is never left without.
8. **State.** A new agent must be able to leave its state readable by the previous version: a change of
   the state's format needs a version of its own that reads both.
9. **Agents up to 0.2.0** do not know the operation: they are updated by hand once more.
10. **When.** One node at a time. A new agent that does not work stops the others; a problem of one
    node only (own registry, `--rm`) does not; a passing one (node busy) is tried again after 15
    minutes. Alert `agent_outdated` when someone has to act.
11. **No table.** The state of a node is read from its last `agent.update` for this version and image.
    The version the agent connects with decides, not the result alone.

## Decision (owner, 29 Dec)

Agents update by themselves on every node, with or without Portainer, right after the central. The
same way everywhere, as above. This replaces the proposal of the specification (Portainer nodes by
the central, the others by running the command again).

## Tests

- Agent: same-repository rule, options carried over, each step cut and resumed.
- With real Docker: update, an image that does not start, one that starts and never connects, the
  service container killed at each step.
- End to end: two nodes, one good update, one that goes back.
