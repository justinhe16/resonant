"""A swarm's caps as people write them (PER-390): ``for=4h``, ``tokens=400M``, ``until=08:00``.

Pure. Each parser raises ``ValueError`` with a short reason for the reply; ``/swarm`` and
``start_swarm`` share them, so a cap means the same typed or said.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

MINUTES_MAX = 7 * 24 * 60  # a week: longer is a typo
_DURATION = re.compile(r"(?:(\d+)\s*d)?\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m(?:in)?)?", re.IGNORECASE)
_TOKENS = re.compile(r"(\d+(?:\.\d+)?)\s*([kmb]?)", re.IGNORECASE)
_CLOCK = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)?", re.IGNORECASE)
_SCALE = {"": 1, "k": 1_000, "m": 1_000_000, "b": 1_000_000_000}


def minutes(text: str) -> int:
    """``30m``, ``4h``, ``1h30m``, ``2d`` or a bare number of minutes."""
    t = text.strip().lower().replace(" ", "")
    if t.isdigit():
        n = int(t)
    else:
        m = _DURATION.fullmatch(t)
        if not t or m is None or not any(m.groups()):
            raise ValueError(f"{text.strip()[:20]!r} isn't a duration like 30m or 4h")
        d, h, mins = (int(g or 0) for g in m.groups())
        n = d * 24 * 60 + h * 60 + mins
    if not 1 <= n <= MINUTES_MAX:
        raise ValueError(f"a swarm runs 1 minute to {MINUTES_MAX // (24 * 60)} days")
    return n


def tokens(text: str) -> int:
    """``400M``, ``2.5B``, ``800k`` or a bare count."""
    m = _TOKENS.fullmatch(text.strip().replace("_", "").replace(",", ""))
    if m is None:
        raise ValueError(f"{text.strip()[:20]!r} isn't a token count like 400M")
    n = int(float(m.group(1)) * _SCALE[m.group(2).lower()])
    if n < 1:
        raise ValueError("a token cap is at least 1")
    return n


def usd(text: str) -> float:
    """``10``, ``$10`` or ``12.50``."""
    try:
        n = float(text.strip().lstrip("$"))
    except ValueError:
        raise ValueError(f"{text.strip()[:20]!r} isn't a dollar amount like 10") from None
    if not n > 0 or n != n:  # NaN
        raise ValueError("a dollar cap is more than 0")
    return n


def until(text: str, now: datetime, tz: ZoneInfo) -> datetime:
    """When ``until`` means, in UTC: ``08:00``, ``8am``, ``8:30pm`` (local, the next one:
    earlier than now is tomorrow) or an ISO time (naive is local). Never in the past."""
    t = text.strip()
    m = _CLOCK.fullmatch(t)
    if m is not None:
        hour, minute = int(m.group(1)), int(m.group(2) or 0)
        meridiem = (m.group(3) or "").lower().replace(".", "")
        if meridiem:
            if not 1 <= hour <= 12:
                raise ValueError(f"{t[:20]!r} isn't a time like 08:00")
            hour = hour % 12 + (12 if meridiem == "pm" else 0)
        if hour > 23 or minute > 59:
            raise ValueError(f"{t[:20]!r} isn't a time like 08:00")
        local = now.astimezone(tz)
        at = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if at <= local:
            at += timedelta(days=1)
        return at.astimezone(ZoneInfo("UTC"))
    try:
        at = datetime.fromisoformat(t)
    except ValueError:
        raise ValueError(f"{t[:30]!r} isn't a time like 08:00 or an ISO time") from None
    if at.tzinfo is None:
        at = at.replace(tzinfo=tz)
    if at <= now:
        raise ValueError("that time has already passed")
    return at.astimezone(ZoneInfo("UTC"))


def fmt_tokens(n: int) -> str:
    """``400M``, ``1.5B``, ``12k``: the start and end lines' counts."""
    for scale, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "k")):
        if n >= scale:
            v = n / scale
            return f"{v:.1f}".rstrip("0").rstrip(".") + suffix
    return str(n)


def fmt_minutes(n: float) -> str:
    """``4h``, ``1h30m``, ``45m``."""
    total = max(0, round(n))
    h, m = divmod(total, 60)
    if h and m:
        return f"{h}h{m}m"
    return f"{h}h" if h else f"{m}m"
