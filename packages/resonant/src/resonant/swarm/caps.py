"""A swarm's caps and its member slots (PER-390). Pure.

Caps. A swarm stops at the first of: its active time (``max_seconds``: time it was running,
not paused or down), its wall clock end (``stop_at``), its tokens (``max_tokens``) and its
dollars (``max_usd``). The engine checks on every usage delta and every tick; the first hit
names ``stop_reason``. What it has used is the larger of the swarm's own counters and the sum
of its members' rows (PER-387's review: a metering write that failed never reached
``swarms.tokens_used``, but the member's row is rewritten with its totals at its next change).

Reserve (PER-394). While a swarm has a conclude step (its verifier, synthesis and publish), it
stops exploring early, at :func:`explore_hit`: when a tenth of its token cap is left, or
``RESERVE_S`` (15 minutes) of a time cap, whichever comes first. A short time cap keeps at most a
quarter of itself back, so a 20 minute swarm still explores for 15. The real caps (:func:`hit`)
still bound the conclude step; past them only its code steps run.

Slots. Members are admitted by a second counter on top of the runner's: at most
``swarm.max_slots`` members working at once over every swarm, and never more than the
runner's sessions minus 2, so two worker slots always stay free for normal runs. Several
swarms share the slots fairly: while another swarm has members waiting, a swarm gets at most
its share (the slots over the swarms that want them), so the second swarm never starves.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from resonant.runners.metering import Usage
from resonant.store.runs import Run
from resonant.store.swarms import Swarm
from resonant.swarm.archs import Budget

Cap = Literal["time", "until", "tokens", "usd"]
FREE_FOR_RUNS = 2  # worker slots a swarm never takes
MIN_MEMBER_S = 60  # a member is never started with less time than this


@dataclass(frozen=True)
class Spent:
    seconds: float
    tokens: int
    usd: float


def spent(swarm: Swarm, members: Sequence[Run], extra_seconds: float = 0.0) -> Spent:
    """What the swarm has used: active time (plus ``extra_seconds`` not yet added), tokens
    and dollars, each the larger of the swarm's counter and its members' sum."""
    rows = Usage()
    for m in members:
        rows += Usage.of_run(m)
    return Spent(
        swarm.active_seconds + max(0.0, extra_seconds),
        max(swarm.tokens_used, rows.tokens),
        max(swarm.usd_used, rows.usd),
    )


def hit(swarm: Swarm, used: Spent, now: datetime) -> Cap | None:
    """The first cap the swarm has reached, or None. The order is the order they are checked
    in; any of them stops it."""
    if swarm.max_seconds is not None and used.seconds >= swarm.max_seconds:
        return "time"
    if swarm.stop_at is not None and now >= swarm.stop_at:
        return "until"
    if swarm.max_tokens is not None and used.tokens >= swarm.max_tokens:
        return "tokens"
    if swarm.max_usd is not None and used.usd >= swarm.max_usd:
        return "usd"
    return None


def remaining_s(swarm: Swarm, used: Spent, now: datetime) -> int | None:
    """Seconds the swarm has left by time (the sooner of its active time and its end), or
    None when it has no time cap. A member's ``max_seconds`` is this, not the runner's."""
    left: list[float] = []
    if swarm.max_seconds is not None:
        left.append(swarm.max_seconds - used.seconds)
    if swarm.stop_at is not None:
        left.append((swarm.stop_at - now).total_seconds())
    return None if not left else max(0, math.floor(min(left)))


def member_slots(max_slots: int, max_runs: int) -> int:
    """How many members may work at once over every swarm (0: none can, and no swarm may
    start)."""
    return max(0, min(max_slots, max_runs - FREE_FOR_RUNS))


def admit(swarm: str, working: Mapping[str, int], waiting: Collection[str], slots: int) -> bool:
    """Whether a member of ``swarm`` may start working now. ``working``: members working per
    swarm; ``waiting``: the swarms with members waiting for a slot (this one's own may be in
    it). Within the slots, a swarm is held to its share while another swarm waits."""
    total = sum(working.values())
    if total >= slots:
        return False
    others = {s for s in waiting if s != swarm}
    if not others:
        return True
    wanting = len(others | {swarm})
    share = max(1, slots // wanting)
    return working.get(swarm, 0) < share


def budget(swarm: Swarm, used: Spent, now: datetime) -> Budget:
    """PER-392: what the swarm has left of each cap, and the smallest share left of any
    (an ``until`` swarm's share is of the time from its start to its end)."""
    shares: list[float] = []
    if swarm.max_seconds:
        shares.append((swarm.max_seconds - used.seconds) / swarm.max_seconds)
    if swarm.stop_at is not None:
        total = (swarm.stop_at - (swarm.started_at or swarm.created_at)).total_seconds()
        if total > 0:
            shares.append((swarm.stop_at - now).total_seconds() / total)
    tokens = None if swarm.max_tokens is None else swarm.max_tokens - used.tokens
    if swarm.max_tokens:
        shares.append((swarm.max_tokens - used.tokens) / swarm.max_tokens)
    usd = None if swarm.max_usd is None else swarm.max_usd - used.usd
    if swarm.max_usd:
        shares.append((swarm.max_usd - used.usd) / swarm.max_usd)
    fraction = None if not shares else max(0.0, min(shares))
    return Budget(remaining_s(swarm, used, now), tokens, usd, fraction)


RESERVE_TOKENS = 0.10  # PER-394: the share of the token cap kept for the conclude step
RESERVE_S = 15 * 60  # ... and of a time cap
RESERVE_TIME_SHARE = 0.25  # ... at most this share of a short one


def _time_reserve(total: float) -> float:
    return min(RESERVE_S, RESERVE_TIME_SHARE * max(0.0, total))


def explore_hit(swarm: Swarm, used: Spent, now: datetime) -> Cap | None:
    """PER-394: the cap whose reserve the swarm reached (or a real cap it reached), else
    None: the point where its explorers stop and its conclude step starts."""
    if (cap := hit(swarm, used, now)) is not None:
        return cap
    if swarm.max_seconds is not None and (
        swarm.max_seconds - used.seconds <= _time_reserve(swarm.max_seconds)
    ):
        return "time"
    if swarm.stop_at is not None:
        total = (swarm.stop_at - (swarm.started_at or swarm.created_at)).total_seconds()
        if (swarm.stop_at - now).total_seconds() <= _time_reserve(total):
            return "until"
    if swarm.max_tokens is not None and used.tokens >= swarm.max_tokens * (1 - RESERVE_TOKENS):
        return "tokens"
    return None


def reserve_left_s(swarm: Swarm, used: Spent, now: datetime) -> int | None:
    """PER-394: seconds a member may explore for: the swarm's time left less its time
    reserve (None: no time cap)."""
    left = remaining_s(swarm, used, now)
    if left is None:
        return None
    keep = 0.0
    if swarm.max_seconds is not None:
        keep = _time_reserve(swarm.max_seconds)
    if swarm.stop_at is not None:
        total = (swarm.stop_at - (swarm.started_at or swarm.created_at)).total_seconds()
        keep = max(keep, _time_reserve(total))
    return max(0, math.floor(left - keep))
