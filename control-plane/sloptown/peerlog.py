"""Network peers of published apps, for Miira's Vibe overview (ops.py, contract §8a.4).

Inbound: every request to a published app's host passes the edge's `forward_auth`
(edge.py), which notes the visitor's address. Outbound: the egress notes the upstream
address (and host name) of every call or tunnel it makes for an app's runtime token.

Notes are summed in memory and written every FLUSH_INTERVAL as one upsert per
(project, direction, UTC day, ip, host), so a busy app costs a dictionary update per
request, not a database write. Each process (control plane, egress) has its own
buffer and flush loop; a crash loses at most FLUSH_INTERVAL of counts.

The addresses are personal data (a pupil's home connection): rows are deleted
RETENTION after their day, and nothing else is stored about the visitor.
"""

import asyncio
import ipaddress
import logging
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import delete, func
from sqlalchemy.dialects.postgresql import insert

from .db import sessionmaker
from .models import AppPeer

log = logging.getLogger(__name__)

FLUSH_INTERVAL = 30.0
PRUNE_INTERVAL = timedelta(hours=1)
RETENTION_DAYS = 30
MAX_BUFFER = 50_000  # distinct keys between flushes; beyond that new peers are dropped

Key = tuple[str, str, date, str, str]  # project, direction, day, ip, host

_buffer: dict[Key, list] = {}  # key -> [count, last_seen]
_last_prune: datetime | None = None


def normal_ip(value: str | None) -> str | None:
    """The address as text, or None if it isn't one (a test client's "testclient")."""
    if not value:
        return None
    try:
        addr = ipaddress.ip_address(value.strip().strip("[]"))
    except ValueError:
        return None
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return str(addr)


def note(project_id: str, direction: str, ip: str | None, host: str | None = None, now: datetime | None = None) -> None:
    """Count one connection of `project_id`'s published app. Never raises."""
    addr = normal_ip(ip)
    if addr is None:
        return
    now = now or datetime.now(UTC)
    key = (project_id, direction, now.date(), addr, (host or "").lower()[:253])
    entry = _buffer.get(key)
    if entry is None:
        if len(_buffer) >= MAX_BUFFER:
            return
        _buffer[key] = [1, now]
    else:
        entry[0] += 1
        if now > entry[1]:
            entry[1] = now


def pending() -> int:
    return len(_buffer)


async def flush() -> int:
    """Write the buffered counts; returns how many rows were upserted."""
    global _buffer
    if not _buffer:
        return 0
    batch, _buffer = _buffer, {}
    rows = [
        {"project_id": k[0], "direction": k[1], "day": k[2], "ip": k[3], "host": k[4], "count": v[0], "last_seen": v[1]}
        for k, v in batch.items()
    ]
    try:
        async with sessionmaker()() as db:
            for i in range(0, len(rows), 1000):
                stmt = insert(AppPeer).values(rows[i : i + 1000])
                stmt = stmt.on_conflict_do_update(
                    index_elements=["project_id", "direction", "day", "ip", "host"],
                    set_={
                        "count": AppPeer.count + stmt.excluded.count,
                        "last_seen": func.greatest(AppPeer.last_seen, stmt.excluded.last_seen),
                    },
                )
                await db.execute(stmt)
            await db.commit()
    except Exception:
        log.exception("writing %d peer rows failed; counts dropped", len(rows))
        return 0
    return len(rows)


def cutoff_day(now: datetime | None = None) -> date:
    """The first day still kept: a row is deleted once its whole day is RETENTION_DAYS old."""
    return ((now or datetime.now(UTC)) - timedelta(days=RETENTION_DAYS)).date() + timedelta(days=1)


async def prune(now: datetime | None = None) -> int:
    async with sessionmaker()() as db:
        result = await db.execute(delete(AppPeer).where(AppPeer.day < cutoff_day(now)))
        await db.commit()
    return result.rowcount or 0


async def flush_loop() -> None:
    """Flush every FLUSH_INTERVAL, prune hourly. Run once per process (control plane, egress)."""
    global _last_prune
    while True:
        await asyncio.sleep(FLUSH_INTERVAL)
        try:
            await flush()
            now = datetime.now(UTC)
            if _last_prune is None or now - _last_prune >= PRUNE_INTERVAL:
                _last_prune = now
                await prune(now)
        except Exception:
            log.exception("peer log maintenance failed")


def reset() -> None:
    """Tests: drop the buffer."""
    global _last_prune
    _buffer.clear()
    _last_prune = None
