from __future__ import annotations

import hmac
import re
from datetime import UTC, date, datetime
from typing import Annotated, Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import case, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.access import OpsAccess
from app.dependencies import SessionDependency
from app.models import WorkbenchDecision, WorkbenchItem, utc_now
from app.security.redaction import redact_sensitive_text

router = APIRouter(prefix="/api/workbench", tags=["workbench"])
Stage = Literal["PENDING", "OPEN", "IN_PROGRESS", "BLOCKED", "DONE", "DISMISSED"]
Source = Literal["LINE", "PLAUD", "GMAIL", "CALENDAR"]
Action = Literal["approve", "dismiss", "start", "block", "complete", "reopen", "edit"]

_TRANSITIONS = {
    "approve": {"PENDING": "OPEN"},
    "dismiss": {"PENDING": "DISMISSED"},
    "start": {"OPEN": "IN_PROGRESS", "BLOCKED": "IN_PROGRESS"},
    "block": {"OPEN": "BLOCKED", "IN_PROGRESS": "BLOCKED"},
    "complete": {"OPEN": "DONE", "IN_PROGRESS": "DONE", "BLOCKED": "DONE"},
    "reopen": {"DONE": "OPEN"},
    "edit": {"OPEN": "OPEN", "IN_PROGRESS": "IN_PROGRESS", "BLOCKED": "BLOCKED"},
}
_TAIPEI = ZoneInfo("Asia/Taipei")
_ID = r"[a-zA-Z0-9_-]{10,200}"
_URL = re.compile(r"(?i)https?://[^\s<>]+")
_LINE_ID = re.compile(r"\b[CUR][a-fA-F0-9]{32}\b")
_CONTROLS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]")


def require_secretary_ingress(
    request: Request,
    token: Annotated[str | None, Header(alias="X-Secretary-Ingest-Token")] = None,
) -> None:
    settings = request.app.state.settings
    expected = settings.secretary_ingest_token
    if len(expected) < 32 or hmac.compare_digest(
        expected.encode(), settings.ops_api_token.encode()
    ):
        raise _error(503, "SECRETARY_INGRESS_NOT_CONFIGURED")
    if not token or not hmac.compare_digest(token.encode(), expected.encode()):
        raise _error(403, "SECRETARY_INGRESS_DENIED")


SecretaryIngress = Annotated[None, Depends(require_secretary_ingress)]


def _allowed_source_url(value: str, source: str) -> bool:
    # Only canonical HTTPS links to the correctly typed existing source.
    # No share/redirect paths, embedded credentials, or arbitrary queries.
    if (
        _CONTROLS.search(value)
        or any(char.isspace() for char in value)
        or "\\" in value
        or "%" in value
    ):
        return False
    try:
        url = urlsplit(value)
    except ValueError:
        return False
    if url.scheme != "https":
        return False
    if source == "PLAUD" and not url.fragment:
        if url.netloc == "docs.google.com":
            return not url.query and bool(re.fullmatch(rf"/document/d/{_ID}/edit", url.path))
        if url.netloc == "drive.google.com":
            return (not url.query and bool(re.fullmatch(rf"/file/d/{_ID}/view", url.path))) or (
                url.path == "/open" and bool(re.fullmatch(rf"id={_ID}", url.query))
            )
    if source == "GMAIL" and url.netloc == "mail.google.com":
        return (
            not url.query
            and bool(re.fullmatch(r"/mail/(?:u/\d+/)?", url.path))
            and bool(re.fullmatch(rf"(?:all|inbox|sent)/{_ID}", url.fragment))
        )
    if source == "CALENDAR" and url.netloc == "calendar.google.com":
        return not url.fragment and bool(
            re.fullmatch(r"/calendar/(?:u/\d+/)?event", url.path)
            and re.fullmatch(rf"eid={_ID}", url.query)
        )
    return False


def _clean(value: str | None) -> str | None:
    if value is None:
        return None
    value = _CONTROLS.sub("", value)
    value = _URL.sub("[連結已遮蔽]", redact_sensitive_text(value) or "")
    value = _LINE_ID.sub("[LINE 識別碼已遮蔽]", value).strip()
    return value or None


def _utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _error(code: int, detail: str) -> HTTPException:
    return HTTPException(code, detail={"error_code": detail})


class SecretarySuggestion(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    source_key: str = Field(pattern=r"^[0-9a-f]{64}$")
    title: str = Field(min_length=1, max_length=180)
    context: str = Field(min_length=1, max_length=700)
    source_type: Source
    source_label: str = Field(min_length=1, max_length=140)
    source_url: str | None = Field(default=None, max_length=500)
    occurred_at: AwareDatetime | None = None
    suggested_owner: str | None = Field(default=None, max_length=120)
    suggested_due_date: date | None = None

    @model_validator(mode="after")
    def validate_source(self) -> SecretarySuggestion:
        if self.source_url is not None and not _allowed_source_url(
            self.source_url, self.source_type
        ):
            raise ValueError("來源連結須為該來源的安全連結")
        return self


class WorkbenchUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    action: Action
    expected_version: int = Field(ge=1, strict=True)
    owner_name: str | None = Field(default=None, min_length=1, max_length=120)
    due_date: date | None = None
    note: str | None = Field(default=None, max_length=1000)


class WorkbenchEvent(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    action: str
    actor: str
    from_status: Stage | None
    to_status: Stage
    note: str | None
    owner_name: str | None
    due_date: date | None
    occurred_at: datetime
    version: int

    @field_validator("occurred_at")
    @classmethod
    def utc_value(cls, value: datetime) -> datetime | None:
        return _utc(value)


class WorkItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    title: str
    context: str
    source_type: Source
    source_label: str
    source_url: str | None
    occurred_at: datetime | None
    status: Stage
    suggested_owner: str | None
    suggested_due_date: date | None
    owner_name: str | None
    due_date: date | None
    note: str | None
    created_at: datetime
    updated_at: datetime
    version: int
    history: list[WorkbenchEvent] = Field(default_factory=list)
    history_has_more: bool = False

    @field_validator("occurred_at", "created_at", "updated_at")
    @classmethod
    def utc_value(cls, value: datetime | None) -> datetime | None:
        return _utc(value)


class WorkbenchPage(BaseModel):
    items: list[WorkItem]
    has_more: bool
    counts: dict[str, int]


class IntakeReceipt(BaseModel):
    id: str
    already_exists: bool


def _audit(
    item: WorkbenchItem, *, action: str, actor: str, previous: str | None, note: str | None
) -> WorkbenchDecision:
    return WorkbenchDecision(
        item_id=item.id,
        version=item.version,
        action=action,
        actor=actor,
        from_status=previous,
        to_status=item.status,
        owner_name=item.owner_name,
        due_date=item.due_date,
        note=note,
        occurred_at=item.updated_at,
    )


def _item_detail(session: Session, item: WorkbenchItem) -> WorkItem:
    events = list(
        session.scalars(
            select(WorkbenchDecision)
            .where(WorkbenchDecision.item_id == item.id, WorkbenchDecision.version <= item.version)
            .order_by(WorkbenchDecision.version.desc())
            .limit(51)
        )
    )
    result = WorkItem.model_validate(item)
    result.history = [WorkbenchEvent.model_validate(event) for event in events[:50]]
    result.history_has_more = len(events) > 50
    return result


@router.get("")
def get_workbench(
    _: OpsAccess,
    session: SessionDependency,
    response: Response,
    status: Stage | None = None,
    limit: int = Query(default=40, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> WorkbenchPage:
    response.headers["Cache-Control"] = "private, no-store"
    stmt = select(WorkbenchItem)
    if status is not None:
        stmt = stmt.where(WorkbenchItem.status == status)
    active = WorkbenchItem.status.in_(("OPEN", "IN_PROGRESS", "BLOCKED"))
    overdue = active & (WorkbenchItem.due_date < utc_now().astimezone(_TAIPEI).date())
    # Rank before pagination: pending decisions, then overdue and blocked work.
    priority = case(
        (WorkbenchItem.status == "PENDING", 0),
        (overdue, 1),
        (WorkbenchItem.status == "BLOCKED", 2),
        (active, 3),
        else_=4,
    )
    active_due = case((active, WorkbenchItem.due_date), else_=None).asc().nulls_last()
    items = list(
        session.scalars(
            stmt.order_by(
                priority, active_due, WorkbenchItem.updated_at.desc(), WorkbenchItem.id.desc()
            )
            .offset(offset)
            .limit(limit + 1)
        )
    )
    counts = dict(
        session.execute(select(WorkbenchItem.status, func.count()).group_by(WorkbenchItem.status))
        .tuples()
        .all()
    )
    return WorkbenchPage(
        items=[WorkItem.model_validate(item) for item in items[:limit]],
        has_more=len(items) > limit,
        counts={stage: counts.get(stage, 0) for stage in STAGES},
    )


STAGES: tuple[Stage, ...] = ("PENDING", "OPEN", "IN_PROGRESS", "BLOCKED", "DONE", "DISMISSED")


@router.post("/intake", status_code=201)
def intake(
    suggestion: SecretarySuggestion,
    _: SecretaryIngress,
    session: SessionDependency,
    response: Response,
) -> IntakeReceipt:
    response.headers["Cache-Control"] = "private, no-store"
    existing_id = select(WorkbenchItem.id).where(WorkbenchItem.source_key == suggestion.source_key)
    if found := session.scalar(existing_id):
        response.status_code = 200
        return IntakeReceipt(id=found, already_exists=True)
    title = _clean(suggestion.title)
    context = _clean(suggestion.context)
    label = _clean(suggestion.source_label)
    if not title or not context or not label:
        raise _error(422, "SUGGESTION_REQUIRES_CONTEXT")
    # Redaction markers may make the input longer than storage column lengths.
    item = WorkbenchItem(
        source_key=suggestion.source_key,
        title=title[:180],
        context=context[:700],
        source_type=suggestion.source_type,
        source_label=label[:140],
        source_url=suggestion.source_url,
        occurred_at=_utc(suggestion.occurred_at),
        suggested_owner=(_clean(suggestion.suggested_owner) or "")[:120] or None,
        suggested_due_date=suggestion.suggested_due_date,
    )
    try:
        session.add(item)
        session.flush()
        session.add(_audit(item, action="intake", actor="SECRETARY", previous=None, note=None))
        session.commit()
    except IntegrityError:
        session.rollback()
        if found := session.scalar(existing_id):
            response.status_code = 200
            return IntakeReceipt(id=found, already_exists=True)
        raise
    return IntakeReceipt(id=item.id, already_exists=False)


@router.get("/items/{item_id}")
def get_item(
    item_id: str, _: OpsAccess, session: SessionDependency, response: Response
) -> WorkItem:
    response.headers["Cache-Control"] = "private, no-store"
    item = session.get(WorkbenchItem, item_id)
    if item is None:
        raise _error(404, "WORK_ITEM_NOT_FOUND")
    return _item_detail(session, item)


@router.patch("/items/{item_id}")
def update_item(
    item_id: str,
    payload: WorkbenchUpdate,
    _: OpsAccess,
    session: SessionDependency,
    response: Response,
) -> WorkItem:
    response.headers["Cache-Control"] = "private, no-store"
    item = session.get(WorkbenchItem, item_id)
    if item is None:
        raise _error(404, "WORK_ITEM_NOT_FOUND")
    if item.version != payload.expected_version:
        raise _error(409, "WORK_ITEM_VERSION_CONFLICT")
    previous = item.status
    target = _TRANSITIONS[payload.action].get(previous)
    if target is None:
        raise _error(409, "INVALID_WORK_ITEM_TRANSITION")

    owner = _clean(payload.owner_name)
    note = _clean(payload.note)
    if payload.action == "approve" and not owner:
        raise _error(422, "WORK_ITEM_OWNER_REQUIRED")
    if payload.action in ("block", "complete") and not note:
        raise _error(422, "WORK_ITEM_NOTE_REQUIRED")
    updates = {
        "status": target,
        "updated_at": utc_now(),
        "version": item.version + 1,
    }
    if payload.action in ("approve", "edit"):
        if "owner_name" in payload.model_fields_set:
            if not owner:
                raise _error(422, "WORK_ITEM_OWNER_REQUIRED")
            updates["owner_name"] = owner[:120]
        if "due_date" in payload.model_fields_set:
            updates["due_date"] = payload.due_date
    if "note" in payload.model_fields_set or payload.action in ("start", "reopen"):
        updates["note"] = note

    # Optimistic concurrency is enforced by the database as well as the first
    # read. The transition and corresponding audit event are one commit.
    updated = session.scalars(
        update(WorkbenchItem)
        .where(WorkbenchItem.id == item_id, WorkbenchItem.version == payload.expected_version)
        .values(**updates)
        .returning(WorkbenchItem),
        execution_options={"populate_existing": True},
    ).first()
    if updated is None:
        raise _error(409, "WORK_ITEM_VERSION_CONFLICT")
    session.add(_audit(updated, action=payload.action, actor="OPS", previous=previous, note=note))
    result = _item_detail(session, updated)
    session.commit()
    return result
