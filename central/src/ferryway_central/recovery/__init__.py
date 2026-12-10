"""Catalog copy and recovery (stage 11): the central saves an encrypted copy of its own catalog
in a dedicated restic repository on every destination, and a new central is rebuilt from a
destination plus the master key. See ``docs/dev/stage11-design.md``."""
