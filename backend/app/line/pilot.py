"""Scope live pilot data before persistence, and expose a summary-only feed."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from secrets import compare_digest
from time import monotonic
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import func, select

from app.dependencies import SessionDependency
from app.models import Channel, IntelligenceObject, IntelligenceSource, Message
from app.security.redaction import redact_sensitive_text

router = APIRouter(prefix="/api/line-pilot", tags=["line-pilot"])
GROUP_ID = re.compile(r"C[0-9a-fA-F]{32}")
PROBE_WORDS = ("TSW-1208", "淡水倉通知測試", "淡水倉收訊測試", "淡水倉試跑測試")


def allowed_ids(group: str, extras: str = "") -> tuple[str, ...]:
    ids = (group, *(part.strip() for part in extras.split(",") if part.strip()))
    return tuple(dict.fromkeys(ids)) if all(GROUP_ID.fullmatch(g) for g in ids) else ()


def scoped_payload(payload: dict[str, Any], group: str, extras: str = "") -> dict[str, Any]:
    raw = payload.get("events")
    groups = allowed_ids(group, extras)
    if not groups or not isinstance(raw, list):
        return {**payload, "events": []}
    return {
        **payload,
        "events": [
            event
            for event in raw
            if isinstance(event, dict)
            and event.get("type") == "message"
            and isinstance(event.get("source"), dict)
            and event["source"].get("type") == "group"
            and event["source"].get("groupId") in groups
            and isinstance(event.get("message"), dict)
            and event["message"].get("type") == "text"
            and isinstance(event["message"].get("text"), str)
        ],
    }


async def discover_group(request: Request, payload: dict[str, Any]) -> None:
    """Identify just the nominated named group; never examine message bodies here."""
    state = request.app.state
    settings = state.settings
    name = settings.line_pilot_discover_group_name
    token = settings.line_channel_access_token
    events = payload.get("events")
    if not name or not token or not isinstance(events, list):
        return
    now = monotonic()
    cache = getattr(state, "line_discovery_seen", {})
    cache = {group: until for group, until in cache.items() if until > now}
    state.line_discovery_seen = cache
    existing = allowed_ids(settings.line_pilot_group_id, settings.line_pilot_extra_group_ids)
    candidates: list[str] = []
    for event in events:
        if not isinstance(event, dict) or not isinstance(event.get("source"), dict):
            continue
        source = event["source"]
        group = source.get("groupId")
        if (
            source.get("type") == "group" and isinstance(group, str)
            and GROUP_ID.fullmatch(group) and group not in existing
            and sha256(group.encode()).digest() not in cache and group not in candidates
        ):
            candidates.append(group)
        if len(candidates) == 3:
            break
    if not candidates or len(cache) >= 90:
        return
    async with httpx.AsyncClient(timeout=1.5, follow_redirects=False, trust_env=False) as client:
        for group in candidates:
            key = sha256(group.encode()).digest()
            cache[key] = now + 60
            try:
                response = await client.get(
                    f"https://api.line.me/v2/bot/group/{group}/summary",
                    headers={"Authorization": f"Bearer {token}"},
                )
                response.raise_for_status()
                summary = response.json()
            except (httpx.HTTPError, ValueError):
                continue
            if not isinstance(summary, dict) or summary.get("groupId") != group:
                continue
            cache[key] = now + 900
            if summary.get("groupName") == name:
                matches = getattr(state, "line_discovery_matches", {})
                if len(matches) < 10 or group in matches:
                    matches[group] = datetime.now(UTC)
                state.line_discovery_matches = matches


@router.get("/group-discovery")
def group_discovery(request: Request) -> dict[str, Any]:
    state = request.app.state
    settings = state.settings
    token = settings.line_pilot_report_token
    if (
        not settings.line_pilot_enabled or not settings.line_pilot_discover_group_name
        or not token or not compare_digest(
            token.encode(), request.headers.get("X-Line-Pilot-Token", "").encode()
        )
    ):
        raise HTTPException(404)
    cutoff = datetime.now(UTC) - timedelta(hours=24)
    matches = getattr(state, "line_discovery_matches", {})
    return {
        "name": settings.line_pilot_discover_group_name,
        "candidates": [
            {"id": group, "verified_at": at} for group, at in matches.items() if at >= cutoff
        ],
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
    if selected not in groups:
        raise HTTPException(404)
    now = datetime.now(UTC)
    group_scope = (
        Channel.external_channel_id == selected,
        Channel.platform == "LINE",
        Message.platform == "LINE",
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
