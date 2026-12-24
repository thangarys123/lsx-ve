# SPDX-License-Identifier: GPL-2.0-only
"""Schedules of jobs. The same file is used by LSX-BS and LSX-VE.

{"every": "hour",  "minute": 15}                          every hour at xx:15
{"every": "day",   "at": "02:00"}                         every day
{"every": "week",  "at": "02:00", "days": [0, 5]}         Monday (0) and Saturday (5)
{"every": "month", "at": "02:00", "day": 1}               on the 1st (31: the last day of a shorter month)
{"every": "never"}                                        only when started by hand

Times are local times of the host.
"""
from __future__ import annotations

import calendar
import re
from datetime import datetime, timedelta
from typing import Optional

from .validate import ValidationError

EVERY = ("never", "hour", "day", "week", "month")
DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
RE_AT = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _int(x, field: str, lo: int, hi: int) -> int:
    if isinstance(x, bool) or not isinstance(x, int) or not lo <= x <= hi:
        raise ValidationError(field, f"must be a number from {lo} to {hi}")
    return x


def validate(s, field: str = "schedule") -> dict:
    if not isinstance(s, dict) or s.get("every") not in EVERY:
        raise ValidationError(field, "must be hourly, daily, weekly, monthly or never")
    every = s["every"]
    if every == "never":
        return {"every": every}
    if every == "hour":
        return {"every": every, "minute": _int(s.get("minute", 0), field + ".minute", 0, 59)}
    at = s.get("at", "02:00")
    if not isinstance(at, str) or not RE_AT.match(at):
        raise ValidationError(field + ".at", "must be a time HH:MM")
    out = {"every": every, "at": at}
    if every == "week":
        days = s.get("days")
        if not isinstance(days, list) or not days or any(d not in range(7) or isinstance(d, bool) for d in days):
            raise ValidationError(field + ".days", "choose at least one day of the week")
        out["days"] = sorted(set(days))
    if every == "month":
        out["day"] = _int(s.get("day", 1), field + ".day", 1, 31)
    return out


def next_run(s: dict, after: float) -> Optional[float]:
    """The first time later than ``after`` (seconds since 1970)."""
    every = s.get("every", "never")
    if every == "never":
        return None
    t = datetime.fromtimestamp(after)
    if every == "hour":
        # in UTC steps: the hour that a change to winter time repeats is not skipped
        c = t.replace(minute=s["minute"], second=0, microsecond=0)
        ts = c.timestamp()
        while ts <= after:
            ts += 3600
        return ts
    hh, mm = (int(x) for x in s["at"].split(":"))
    for i in range(0, 800):
        d = t.date() + timedelta(days=i)
        if every == "week" and d.weekday() not in s["days"]:
            continue
        if every == "month" and d.day != min(s["day"], calendar.monthrange(d.year, d.month)[1]):
            continue
        ts = datetime(d.year, d.month, d.day, hh, mm).timestamp()
        if ts > after:
            return ts
    return None


def text(s: dict) -> str:
    every = s.get("every", "never")
    if every == "hour":
        return f"every hour at xx:{s['minute']:02d}"
    if every == "day":
        return f"every day at {s['at']}"
    if every == "week":
        return ", ".join(DAYS[d] for d in s["days"]) + f" at {s['at']}"
    if every == "month":
        return f"monthly on day {s['day']} at {s['at']}"
    return "manual"
