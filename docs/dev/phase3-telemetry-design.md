# Optional telemetry (phase 3)

The specification fixes: off until an administrator switches it on (owner, 4 Dec); with it off,
Ferryway makes no call outside. Its proposal, followed here: the exact message is shown before; it
holds version, number of nodes and stacks, kinds of destination and a random identifier; never
names, addresses, definitions or contents.

Own proposals:

1. **Receiver.** No address is written in the code: `FERRYWAY_TELEMETRY_URL` names it (`https` only). It is
   empty until the project has a receiver, and then telemetry cannot be switched on. The receiver is
   not part of this work and waits for the owner.
2. **Message**, one JSON object by `POST`: `format` (1), `installation` (random UUID), `version`, `nodes`
   (not revoked), `stacks` (present), `destination_kinds` (sorted, without repeats). Nothing else, no
   headers that tell the installation apart. The receiver sees the address of the sender, as with any
   call; the page says so.
3. **Identifier.** Drawn when telemetry is switched on, deleted when it is switched off: switching it
   on again makes a new one.
4. **When.** Once a week, first within the hour. A failed send is tried again the next day and raises
   no alert. No answer is read. No redirect is followed.
5. Switching on and off needs an administrator with a code, and goes in the audit log.
