"""The allow-swarm switch (PER-391): the owner turns swarm research off when they need their
Claude usage for product work, and back on when it is free again.

One kv flag, ``swarm_allowed`` (a boolean, default ``False``), read and written like
``killswitch``'s ``paused``: a missing or non-boolean row counts as off. A swarm may run only
when ``swarm.enabled`` (config) and this flag are both true. Flipping it is the engine's job
(``SwarmEngine.set_allowed``: it pauses or resumes the swarms); this module owns the flag and
its audit row, which names who changed it and how (``text``: ``/swarm on|off`` or the brain's
``set_swarm_allowed``; ``dashboard``: the loopback ``POST /api/swarm/allowed``).
"""

from __future__ import annotations

import sqlite3
from typing import Literal

from resonant.store.audit import audit
from resonant.store.db import atomic, kv_get, kv_set

ALLOWED_KEY = "swarm_allowed"
Via = Literal["text", "dashboard"]


def is_allowed(conn: sqlite3.Connection) -> bool:
    """The flag; anything but ``True`` (missing, garbage) is off."""
    return kv_get(conn, ALLOWED_KEY) is True


def set_allowed(conn: sqlite3.Connection, allowed: bool, *, actor: str, via: Via) -> bool:
    """Set the flag. True when it changed; a change is audited with who and how."""
    with atomic(conn):
        before = is_allowed(conn)
        kv_set(conn, ALLOWED_KEY, allowed)
        if before != allowed:
            audit(conn, "swarm.switch", allowed=allowed, before=before, requested_by=actor,
                  via=via)  # fmt: skip
    return before != allowed
