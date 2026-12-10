"""Agent channel: one WebSocket per node, opened by the agent through the internal proxy.

- :mod:`.protocol`: versions, limits, close codes, frame encoding.
- :mod:`.registry`: live connections, one per node; a newer connection supersedes the older.
- :mod:`.identity`: node identification from the client certificate fingerprint forwarded by
  the internal proxy.
- :mod:`.handler`: the connection life cycle (Hello, Welcome, heartbeats, renewal).
- :mod:`.renewal`: certificate renewal state machine.
- :mod:`.monitor`: reachability and certificate expiry checks, alert hooks.
"""
