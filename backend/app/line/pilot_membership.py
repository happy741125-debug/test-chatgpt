"""Persist membership changes from the already signature-verified LINE envelope."""
from __future__ import annotations

import re
from time import time
from typing import Any

from sqlalchemy import and_, or_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.models import LinePilotMembership

_GROUP = re.compile(r"C[0-9a-fA-F]{32}")


def current_join_ms(session: Session, group_id: str | None, since: int) -> int | None:
    if not since or not group_id or not _GROUP.fullmatch(group_id):
        return None
    membership = session.get(LinePilotMembership, group_id)
    if membership and membership.active and membership.event_at_ms >= since:
        return membership.event_at_ms
    return None


def filter_automatic_group_events(
    session: Session, payload: dict[str, Any], since: int,
) -> set[int]:
    if not since or not isinstance(payload.get("events"), list):
        return set()
    if not session.bind or session.bind.dialect.name not in {"postgresql", "sqlite"}:
        raise RuntimeError("LINE pilot membership persistence is unavailable")
    insert = pg_insert if session.bind.dialect.name == "postgresql" else sqlite_insert
    upper = int(time() * 1000) + 300_000
    members = LinePilotMembership.__table__
    relevant: list[tuple[int, str, str, int]] = []
    for index, event in enumerate(payload["events"]):
        if not isinstance(event, dict):
            continue
        source = event.get("source")
        stamp = event.get("timestamp")
        if (
            not isinstance(source, dict) or source.get("type") != "group"
            or type(stamp) is not int or not since <= stamp <= upper
        ):
            continue
        kind = event.get("type")
        group = source.get("groupId")
        if not isinstance(group, str) or not _GROUP.fullmatch(group):
            continue
        if kind in ("join", "leave") and event.get("mode") == "active":
            active = kind == "join"
            stmt = insert(members).values(group_id=group, event_at_ms=stamp, active=active)
            session.execute(stmt.on_conflict_do_update(
                index_elements=[members.c.group_id],
                set_={"event_at_ms": stamp, "active": active},
                where=or_(members.c.event_at_ms < stamp, and_(
                    members.c.event_at_ms == stamp, members.c.active.is_(True), not active,
                )),
            ))
        if kind == "message" and event.get("mode") == "active":
            relevant.append((index, group, kind, stamp))
    # Query after processing the entire batch; a leave wins over earlier data in that batch.
    result: set[int] = set()
    joins = {gid: current_join_ms(session, gid, since) for gid in {row[1] for row in relevant}}
    for index, gid, _, stamp in relevant:
        when = joins[gid]
        if when is not None and stamp >= when:
            result.add(index)
    return result
