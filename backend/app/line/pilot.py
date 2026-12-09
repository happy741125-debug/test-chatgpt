"""Scope live pilot data before persistence, and expose a summary-only feed."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from secrets import compare_digest
from time import monotonic
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import and_, func, or_, select

from app.dependencies import SessionDependency
from app.line.pilot_membership import current_join_ms
from app.models import Channel, IntelligenceObject, IntelligenceSource, LinePilotMembership, Message
from app.security.redaction import redact_sensitive_text

router = APIRouter(prefix="/api/line-pilot", tags=["line-pilot"])
GROUP_ID = re.compile(r"C[0-9a-fA-F]{32}")
PROBE_WORDS = ("TSW-1208", "淡水倉通知測試", "淡水倉收訊測試", "淡水倉試跑測試")


def allowed_ids(group: str, extras: str = "") -> tuple[str, ...]:
    ids = (group, *(part.strip() for part in extras.split(",") if part.strip()))
    return tuple(dict.fromkeys(ids)) if all(GROUP_ID.fullmatch(g) for g in ids) else ()


def scoped_payload(
    payload: dict[str, Any],
    group: str,
    extras: str = "",
    *,
    automatic_events: set[int] | None = None,
) -> dict[str, Any]:
    raw = payload.get("events")
    groups = allowed_ids(group, extras)
    if not groups or not isinstance(raw, list):
        return {**payload, "events": []}
    return {
        **payload,
        "events": [
            event
            for index, event in enumerate(raw)
            if isinstance(event, dict)
            and event.get("type") == "message"
            and isinstance(event.get("source"), dict)
            and event["source"].get("type") == "group"
            and (event["source"].get("groupId") in groups or index in (automatic_events or ()))
            and isinstance(event.get("message"), dict)
            and event["message"].get("type") == "text"
            and isinstance(event["message"].get("text"), str)
        ],
    }


def discovery_names(raw: str) -> set[str]:
    if not raw:
        return set()
    if not raw.startswith("["):
        return {raw}
    try:
        entries = json.loads(raw)
    except ValueError:
        return set()
    if not isinstance(entries, list) or len(entries) > 25:
        return set()
    return {name for name in entries if isinstance(name, str) and 0 < len(name) <= 130}


def discovery_key(settings: Any, name: str) -> str:
    scope = sha256(settings.line_pilot_report_token.encode()).hexdigest()[:20]
    digest = sha256(name.encode()).hexdigest()
    return f"line-pilot-discovery:{scope}:{digest}"


async def discover_group(request: Request, payload: dict[str, Any]) -> None:
    """Record only identities of nominated groups, not their chat messages or members."""
    state = request.app.state
    settings = state.settings
    names = discovery_names(settings.line_pilot_discover_group_name)
    token = settings.line_channel_access_token
    events = payload.get("events")
    if not names or not token or not settings.line_pilot_report_token:
        return
    if not isinstance(events, list):
        return
    now = monotonic()
    cache = getattr(state, "line_discovery_seen", {})
    for key, until in tuple(cache.items()):
        if until <= now:
            cache.pop(key, None)
    state.line_discovery_seen = cache
    if len(cache) >= 512:
        return
    existing = allowed_ids(settings.line_pilot_group_id, settings.line_pilot_extra_group_ids)
    candidates: list[tuple[str, bytes]] = []
    for event in events:
        if not isinstance(event, dict) or not isinstance(event.get("source"), dict):
            continue
        source = event["source"]
        group = source.get("groupId")
        if (
            source.get("type") != "group" or not isinstance(group, str)
            or not GROUP_ID.fullmatch(group) or group in existing
        ):
            continue
        key = sha256(group.encode()).digest()
        if key in cache:
            continue
        cache[key] = now + 60
        candidates.append((group, key))
        if len(candidates) == 5 or len(cache) >= 512:
            break
    if not candidates:
        return

    async def verify(client: httpx.AsyncClient, group: str, key: bytes) -> None:
        try:
            response = await client.get(
                f"https://api.line.me/v2/bot/group/{group}/summary",
                headers={"Authorization": f"Bearer {token}"},
            )
            state.line_discovery_lookup_status = response.status_code
            response.raise_for_status()
            summary = response.json()
        except (httpx.HTTPError, ValueError):
            return
        if not isinstance(summary, dict) or summary.get("groupId") != group:
            return
        cache[key] = now + 900
        name = summary.get("groupName")
        if not isinstance(name, str) or name not in names:
            return
        at = datetime.now(UTC)
        matches = getattr(state, "line_discovery_matches", {})
        per_name = matches.setdefault(name, {})
        if len(per_name) >= 5 and group not in per_name:
            return
        per_name[group] = at
        state.line_discovery_matches = matches
        if settings.app_env != "test":
            try:
                async with Redis.from_url(
                    settings.redis_url, socket_connect_timeout=0.6, socket_timeout=0.6
                ) as redis:
                    registry = discovery_key(settings, name)
                    async with redis.pipeline(transaction=True) as commands:
                        commands.zadd(registry, {group: at.timestamp()})
                        commands.zremrangebyrank(registry, 0, -11)
                        commands.expire(registry, 72 * 3600)
                        await commands.execute()
            except (RedisError, OSError, ValueError):
                pass  # In-memory result is still available for this process.

    async with httpx.AsyncClient(timeout=1.5, follow_redirects=False, trust_env=False) as client:
        await asyncio.gather(*(verify(client, group, key) for group, key in candidates))


@router.get("/group-discovery")
async def group_discovery(request: Request) -> dict[str, Any]:
    state = request.app.state
    settings = state.settings
    token = settings.line_pilot_report_token
    names = discovery_names(settings.line_pilot_discover_group_name)
    if (
        not settings.line_pilot_enabled or not names
        or not token or not compare_digest(
            token.encode(), request.headers.get("X-Line-Pilot-Token", "").encode()
        )
    ):
        raise HTTPException(404)
    cutoff = datetime.now(UTC) - timedelta(hours=72)
    local = getattr(state, "line_discovery_matches", {})
    names_sorted = sorted(names)
    matches = {name: dict(local.get(name, {})) for name in names_sorted}
    if settings.app_env != "test":
        try:
            async with Redis.from_url(
                settings.redis_url, socket_connect_timeout=0.6, socket_timeout=0.6,
                decode_responses=True,
            ) as redis, redis.pipeline(transaction=False) as commands:
                for name in names_sorted:
                    commands.zrangebyscore(
                        discovery_key(settings, name), cutoff.timestamp(), "+inf",
                        withscores=True,
                    )
                for name, entries in zip(names_sorted, await commands.execute(), strict=True):
                    for group, at in entries:
                        if GROUP_ID.fullmatch(group):
                            matches[name][group] = datetime.fromtimestamp(at, tz=UTC)
        except (RedisError, OSError, ValueError):
            pass
    return {
        "groups": [
            {"name": name, "candidates": [
                {"id": group, "verified_at": at}
                for group, at in sorted(matches[name].items()) if at >= cutoff
            ]}
            for name in names_sorted
        ],
        "lookup_configured": bool(settings.line_channel_access_token),
        "lookup_status": getattr(state, "line_discovery_lookup_status", None),
    }


def inspect_owner_probe(
    request: Request, payload: dict[str, Any], owner_id: str, expected_group_id: str
) -> None:
    """Only recognize the verified owner's exact probe after signature validation.

    Keep one expiring diagnostic in memory. No chat content or user ID is retained.
    """
    events = payload.get("events")
    if not owner_id or not isinstance(events, list):
        return
    for event in events:
        if not isinstance(event, dict) or event.get("type") != "message":
            continue
        message, source = event.get("message"), event.get("source")
        if not isinstance(message, dict) or not isinstance(source, dict):
            continue
        if (
            source.get("userId") == owner_id
            and message.get("type") == "text"
            and message.get("text") == "【淡水倉收訊測試】"
        ):
            channel = source.get("groupId") or source.get("roomId")
            if isinstance(channel, str) and re.fullmatch(r"[CR][0-9a-fA-F]{32}", channel):
                request.app.state.line_pilot_last_probe = (
                    datetime.now(UTC),
                    source.get("type"),
                    channel,
                    channel == expected_group_id,
                )


@router.get("/probe-diagnostic")
def probe_diagnostic(request: Request) -> dict[str, Any]:
    settings = request.app.state.settings
    token = settings.line_pilot_report_token
    supplied = request.headers.get("X-Line-Pilot-Token", "")
    if (
        not settings.line_pilot_enabled
        or not token
        or not compare_digest(token.encode(), supplied.encode())
    ):
        raise HTTPException(404)
    result = getattr(request.app.state, "line_pilot_last_probe", None)
    if result and result[0] >= datetime.now(UTC) - timedelta(minutes=20):
        when, kind, channel, matches = result
        return {"at": when, "source_type": kind, "candidate_id": channel, "matches": matches}
    return {"at": None}


@router.get("/automatic-groups")
async def automatic_groups(request: Request, session: SessionDependency) -> dict[str, Any]:
    settings = request.app.state.settings
    token = settings.line_pilot_report_token
    supplied = request.headers.get("X-Line-Pilot-Token", "")
    cutoff = settings.line_pilot_auto_join_since_ms
    if not settings.line_pilot_enabled or not token or not compare_digest(
        token.encode(), supplied.encode()
    ):
        raise HTTPException(404)
    if not cutoff:
        return {"enabled": False, "groups": []}
    memberships = session.scalars(select(LinePilotMembership).where(
        LinePilotMembership.active.is_(True), LinePilotMembership.event_at_ms >= cutoff,
    ).order_by(LinePilotMembership.group_id)).all()
    async def lookup(client: httpx.AsyncClient, row: LinePilotMembership) -> dict[str, Any]:
        name = None
        if settings.line_channel_access_token:
            try:
                response = await client.get(
                    f"https://api.line.me/v2/bot/group/{row.group_id}/summary",
                    headers={"Authorization": f"Bearer {settings.line_channel_access_token}"},
                )
                response.raise_for_status()
                item = response.json()
                if isinstance(item, dict) and item.get("groupId") == row.group_id:
                    value = item.get("groupName")
                    if isinstance(value, str):
                        name = redact_sensitive_text(value[:130])
            except (httpx.HTTPError, ValueError):
                pass
        return {"id": row.group_id, "name": name, "joined_at_ms": row.event_at_ms}
    limits = httpx.Limits(max_connections=5)
    async with httpx.AsyncClient(
        timeout=2, follow_redirects=False, trust_env=False, limits=limits,
    ) as client:
        data = await asyncio.gather(*(lookup(client, row) for row in memberships))
    return {"enabled": True, "groups": data}


_ROUTINE = re.compile(r"[\s、，。！!？?～~👍👌]+")
_ONLY_ACK = {"收到", "了解", "好的", "好", "ok", "okay", "謝謝", "辛苦了"}


@router.get("/conversation-delta")
def conversation_delta(
    request: Request,
    session: SessionDependency,
    group_id: str,
    since: datetime,
    after_id: str = "",
) -> dict[str, Any]:
    """Bounded single-group text feed for digesting, not a raw webhook export."""
    settings = request.app.state.settings
    secret = settings.line_pilot_report_token
    supplied = request.headers.get("X-Line-Pilot-Token", "")
    cutoff = settings.line_pilot_digest_since_ms
    if (
        not settings.line_pilot_enabled or not cutoff or not secret
        or not compare_digest(secret.encode(), supplied.encode())
        or not GROUP_ID.fullmatch(group_id)
    ):
        raise HTTPException(404)
    if since.utcoffset() is None or len(after_id) > 36:
        raise HTTPException(422)
    ids = allowed_ids(settings.line_pilot_group_id, settings.line_pilot_extra_group_ids)
    if group_id not in ids:
        joined_at = current_join_ms(session, group_id, settings.line_pilot_auto_join_since_ms)
        if joined_at is None:
            raise HTTPException(404)
        cutoff = max(cutoff, joined_at)
    start = datetime.fromtimestamp(cutoff / 1000, tz=UTC)
    # Cursor is received_at rather than LINE's source time, so late arrivals are not missed.
    rows = session.execute(
        select(Message.id, Message.received_at, Message.source_created_at, Message.text)
        .join(Channel, Channel.id == Message.channel_id)
        .where(
            Channel.platform == "LINE",
            Channel.external_channel_id == group_id,
            Message.platform == "LINE",
            Message.message_type == "text",
            Message.source_created_at >= start,
            or_(Message.received_at > since,
                and_(Message.received_at == since, Message.id > after_id)),
        )
        .order_by(Message.received_at, Message.id)
        .limit(51)
    ).all()
    items = []
    for mid, _received, happened, value in rows[:50]:
        cleaned = (redact_sensitive_text((value or "")[:2000]) or "").strip()
        if not cleaned or _ROUTINE.sub("", cleaned).lower() in _ONLY_ACK:
            continue
        items.append({"id": mid, "at": happened, "text": cleaned})
    end = rows[min(len(rows), 50) - 1] if rows else None
    cursor = None
    if end is not None:
        received = end.received_at
        if received.utcoffset() is None:  # SQLite stores date-times without a timezone.
            received = received.replace(tzinfo=UTC)
        cursor = {"since": received, "after_id": end.id}
    return {"items": items, "cursor": cursor, "has_more": len(rows) > 50}


@router.get("/updates")
def updates(
    request: Request, session: SessionDependency, group_id: str | None = None
) -> dict[str, Any]:
    settings = request.app.state.settings
    token = settings.line_pilot_report_token
    supplied = request.headers.get("X-Line-Pilot-Token", "")
    if (
        not settings.line_pilot_enabled
        or not allowed_ids(settings.line_pilot_group_id, settings.line_pilot_extra_group_ids)
        or not token
        or not compare_digest(token.encode(), supplied.encode())
    ):
        raise HTTPException(404)

    selected = group_id or settings.line_pilot_group_id
    groups = allowed_ids(settings.line_pilot_group_id, settings.line_pilot_extra_group_ids)
    joined_at = None
    if selected not in groups:
        joined = current_join_ms(session, selected, settings.line_pilot_auto_join_since_ms)
        if joined is None:
            raise HTTPException(404)
        joined_at = datetime.fromtimestamp(joined / 1000, tz=UTC)
    now = datetime.now(UTC)
    group_scope = (
        Channel.external_channel_id == selected,
        Channel.platform == "LINE",
        Message.platform == "LINE",
        *((Message.source_created_at >= joined_at,) if joined_at else ()),
    )
    last_message = session.scalar(
        select(func.max(Message.source_created_at))
        .join(Channel, Channel.id == Message.channel_id)
        .where(*group_scope)
    )
    recent_messages = session.execute(
        select(Message.id, Message.source_created_at, Message.text)
        .join(Channel, Channel.id == Message.channel_id)
        .where(*group_scope, Message.source_created_at >= now - timedelta(days=2))
        .order_by(Message.source_created_at.desc())
        .limit(100)
    ).all()
    probe = next(
        (
            {"id": mid, "at": happened_at}
            for mid, happened_at, msg in recent_messages
            if msg and any(marker in msg for marker in PROBE_WORDS)
        ),
        None,
    )
    has_source = (
        select(IntelligenceSource.id)
        .join(Message, Message.id == IntelligenceSource.message_id)
        .join(Channel, Channel.id == Message.channel_id)
        .where(IntelligenceSource.intelligence_id == IntelligenceObject.id, *group_scope)
        .exists()
    )
    has_outside_source = (
        select(IntelligenceSource.id)
        .join(Message, Message.id == IntelligenceSource.message_id)
        .join(Channel, Channel.id == Message.channel_id)
        .where(
            IntelligenceSource.intelligence_id == IntelligenceObject.id,
            (
                (Channel.external_channel_id != selected)
                | (Channel.platform != "LINE")
                | (Message.platform != "LINE")
                | ((Message.source_created_at < joined_at) if joined_at else False)
            ),
        )
        .exists()
    )
    cards = session.scalars(
        select(IntelligenceObject)
        .where(
            has_source,
            ~has_outside_source,
            IntelligenceObject.last_changed_at >= now - timedelta(days=2),
            IntelligenceObject.status.in_(("OPEN", "IN_PROGRESS", "WAITING", "OVERDUE")),
            (
                IntelligenceObject.priority_level.in_(("P0", "P1"))
                | IntelligenceObject.requires_user_action.is_(True)
                | (IntelligenceObject.attention_level == "BOSS")
            ),
        )
        .order_by(IntelligenceObject.priority_level, IntelligenceObject.last_changed_at.desc())
        .limit(25)
    ).all()
    return {
        "last_message": last_message,
        "probe": probe,
        "cards": [
            {
                "id": card.id,
                "updated_at": card.last_changed_at,
                "title": (redact_sensitive_text(card.title) or "")[:150],
                "summary": (redact_sensitive_text(card.summary) or "")[:450],
                "priority": card.priority_level,
                "deadline_at": card.deadline_at,
                "requires_action": card.requires_user_action,
            }
            for card in cards
        ],
    }
