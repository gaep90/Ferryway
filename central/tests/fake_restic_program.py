"""A fake restic program for the stage 9 unit tests: ``python fake_restic_program.py <state>
<restic arguments>``. The state file (JSON) holds the snapshots and scripted answers:

- ``snapshots``: list of snapshot objects as ``restic snapshots --json`` prints them;
- ``exit``: ``{command: [code, ...]}`` exit codes to use, consumed one per call;
- ``check``: ``{"num_errors": n, "broken_packs": [...]}`` for the summary of ``check``;
- ``calls``: every call is appended (arguments only);
- ``locked``: a stale exclusive lock: every command without ``--no-lock`` exits 11 until
  ``unlock`` runs (restic 0.20.0, the stage 9 stale-lock check).

``forget`` behaves like restic 0.20.0 (check M1): one missing id and nothing is removed, exit 1.
Only test values; never a real repository.
"""

import json
import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    state_path = Path(argv[0])
    args = argv[1:]
    while args and args[0] in ("-r", "--no-cache", "-o"):
        args = args[2:] if args[0] in ("-r", "-o") else args[1:]
    state = json.loads(state_path.read_text())
    state.setdefault("calls", []).append(args)
    command = args[0] if args else ""
    scripted = state.get("exit", {}).get(command) or []
    code = scripted.pop(0) if scripted else None
    if command == "unlock":
        state["locked"] = False
    elif code is None and state.get("locked") and "--no-lock" not in args:
        code = 11
    out = ""
    err = ""
    if code is None or code == 0:
        code = 0
        if command == "snapshots":
            out = json.dumps(state.get("snapshots", []))
        elif command == "cat":
            out = json.dumps({"version": 2, "id": "f" * 64})
        elif command == "forget":
            ids = [a for a in args[1:] if not a.startswith("-")]
            known = {s["id"] for s in state.get("snapshots", [])}
            missing = [i for i in ids if i not in known]
            if missing:
                code = 1
                err = f"Fatal: failed to load snapshot {missing[0][:8]}: no such file or directory"
            else:
                state["snapshots"] = [s for s in state["snapshots"] if s["id"] not in ids]
        elif command == "check":
            summary = {"message_type": "summary", "num_errors": 0, "broken_packs": []}
            summary.update(state.get("check", {}))
            out = json.dumps(summary)
            code = 1 if summary["num_errors"] else 0
    elif command == "check" and code == 1 and state.get("check_summary_on_error", True):
        summary = {"message_type": "summary", "num_errors": 0, "broken_packs": []}
        summary.update(state.get("check", {}))
        out = json.dumps(summary)
    else:
        err = state.get("stderr", f"Fatal: scripted exit {code}")
    state_path.write_text(json.dumps(state))
    sys.stdout.write(out)
    sys.stderr.write(err)
    return int(code)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
