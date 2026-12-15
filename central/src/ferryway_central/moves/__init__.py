"""Changing a stack's destination when it already has copies (owner decision of 11 Dec; design
``docs/dev/destination-change-design.md``).

At each change the administrator chooses: move the copies (``restic copy`` to the new
destination's repository, verified, then forgotten and pruned on the old one) or keep them on
the old destination, still listed and restorable from there. Both are operations of type
``destination.change`` run by the central (:mod:`.service`).
"""
