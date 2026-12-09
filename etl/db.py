"""SQLite access for the events table."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Iterable

from .config import DB_PATH
from .events import COLUMNS, to_row, validate_event

SCHEMA = Path(__file__).with_name("schema.sql")


def connect(path: Path | str = DB_PATH) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


def init_db(con: sqlite3.Connection) -> None:
    con.executescript(SCHEMA.read_text(encoding="utf-8"))
    con.commit()


def upsert_events(con: sqlite3.Connection, events: Iterable[dict]) -> dict[str, int]:
    """Insert new events and refresh existing ones (matched on event_id).

    A re-run refreshes content if the publisher corrected a row, but keeps the
    original ingested_at. Returns counts of inserted and refreshed rows.
    """
    cols = ", ".join(COLUMNS)
    marks = ", ".join("?" for _ in COLUMNS)
    updates = ", ".join(f"{c}=excluded.{c}" for c in COLUMNS if c != "event_id")
    sql = (
        f"INSERT INTO events ({cols}) VALUES ({marks}) "
        f"ON CONFLICT(event_id) DO UPDATE SET {updates}"
    )
    rows = []
    for ev in events:
        validate_event(ev)
        rows.append(to_row(ev))
    ids = [r[0] for r in rows]
    existing = set()
    for i in range(0, len(ids), 900):
        chunk = ids[i:i + 900]
        q = f"SELECT event_id FROM events WHERE event_id IN ({','.join('?' * len(chunk))})"
        existing.update(r[0] for r in con.execute(q, chunk))
    with con:
        con.executemany(sql, rows)
    return {"inserted": len(set(ids) - existing), "refreshed": len(existing)}


def remove_stale(con: sqlite3.Connection, source: str, keep_ids: Iterable[str]) -> int:
    """Delete this source's events whose id is not in keep_ids; return how many.

    Call only after a FULL run of the source (never with --limit): an event the
    latest file no longer produces (an order the publisher withdrew, or a row a
    changed filter now drops) would otherwise stay and inflate the measures.
    Refuses an empty keep set, so a failed parse cannot wipe a source.
    """
    keep = set(keep_ids)
    if not keep:
        raise ValueError(f"refusing to remove every {source} event: the new batch is empty")
    stale = [eid for (eid,) in con.execute("SELECT event_id FROM events WHERE source=?", (source,))
             if eid not in keep]
    with con:
        for i in range(0, len(stale), 900):
            chunk = stale[i:i + 900]
            con.execute(f"DELETE FROM events WHERE event_id IN ({','.join('?' * len(chunk))})", chunk)
    return len(stale)
