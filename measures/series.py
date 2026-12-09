"""Time windows for measures and indicators.

Every series is cut in Toronto local time (a week starts Monday 00:00, a month on
the 1st) and the window edges are converted to UTC before they reach a measure,
so a measure never needs to know about time zones or resolutions.

    periods("2026-01-01", "2026-08-01", "month")
      -> [{"label": "2026-01", "start": "2026-01-01T05:00:00Z", "end": "2026-02-01T05:00:00Z"}, ...]
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from etl.events import toronto_to_utc

RESOLUTIONS = ("week", "month", "quarter", "year")


def _d(v) -> date:
    if isinstance(v, date):
        return v
    return datetime.fromisoformat(str(v)[:10]).date()


def _floor(d: date, res: str) -> date:
    if res == "week":
        return d - timedelta(days=d.weekday())
    if res == "month":
        return d.replace(day=1)
    if res == "quarter":
        return date(d.year, 3 * ((d.month - 1) // 3) + 1, 1)
    if res == "year":
        return date(d.year, 1, 1)
    raise ValueError(f"resolution must be one of {RESOLUTIONS}")


def _next(d: date, res: str) -> date:
    if res == "week":
        return d + timedelta(days=7)
    if res == "month":
        return date(d.year + d.month // 12, d.month % 12 + 1, 1)
    if res == "quarter":
        m = d.month + 3
        return date(d.year + (m - 1) // 12, (m - 1) % 12 + 1, 1)
    return date(d.year + 1, 1, 1)


def label(d: date, res: str) -> str:
    if res == "week":
        y, w, _ = d.isocalendar()
        return f"{y}-W{w:02d}"
    if res == "month":
        return f"{d.year}-{d.month:02d}"
    if res == "quarter":
        return f"{d.year}-Q{(d.month - 1) // 3 + 1}"
    return str(d.year)


def periods(start, end, res: str, complete_only: bool = True) -> list[dict]:
    """Periods covering [start, end) in local dates. complete_only drops a period that
    starts before `start` or ends after `end`, so partial weeks/months are never compared
    with full ones."""
    s, e = _d(start), _d(end)
    out = []
    p = _floor(s, res)
    while p < e:
        n = _next(p, res)
        if not complete_only or (p >= s and n <= e):
            out.append({"label": label(p, res), "local_start": p.isoformat(), "local_end": n.isoformat(),
                        "start": toronto_to_utc(p), "end": toronto_to_utc(n)})
        p = n
    return out


def shift_back(start, res: str, n: int) -> date:
    """Local date n periods before the period containing `start`."""
    p = _floor(_d(start), res)
    for _ in range(n):
        p = _floor(p - timedelta(days=1), res)
    return p


def data_window(con, source: str = "ltb_orders") -> tuple[date, date]:
    """First local date with data and the day after the last complete local date."""
    from zoneinfo import ZoneInfo
    first, last = con.execute("SELECT MIN(event_time), MAX(event_time) FROM events WHERE source=?",
                              (source,)).fetchone()
    tz = ZoneInfo("America/Toronto")
    f = datetime.fromisoformat(first.replace("Z", "+00:00")).astimezone(tz).date()
    lst = datetime.fromisoformat(last.replace("Z", "+00:00")).astimezone(tz).date()
    return f, lst + timedelta(days=1)
