from __future__ import annotations

import hashlib

import pytest

OPS = {"X-Ops-Token": "test-ops-token"}
SECRET = "test-only-ingress-8e43c992ba2d44f88902970f0bf482c2"
INGRESS = {"X-Secretary-Ingest-Token": SECRET}


@pytest.fixture
def workbench(test_context):  # type: ignore[no-untyped-def]
    client, _, _ = test_context
    client.app.state.settings.secretary_ingest_token = SECRET
    return client


def _proposal(key: str = "test-sample", **changes):  # type: ignore[no-untyped-def]
    return {
        "source_key": hashlib.sha256(key.encode()).hexdigest(),
        "title": "確認包材到貨日",
        "context": "假資料：供應商待回覆，評估是否追蹤。",
        "source_type": "LINE",
        "source_label": "測試倉務群",
        "occurred_at": "2026-12-10T08:10:00+08:00",
        "suggested_owner": "倉務窗口",
        "suggested_due_date": "2026-12-12",
        **changes,
    }


def _create(client, key="test-sample", **changes):  # type: ignore[no-untyped-def]
    result = client.post("/api/workbench/intake", headers=INGRESS, json=_proposal(key, **changes))
    assert result.status_code == 201, result.text
    return result.json()["id"]


def _patch(client, item, action, version, **changes):  # type: ignore[no-untyped-def]
    return client.patch(
        f"/api/workbench/items/{item}",
        headers=OPS,
        json={"action": action, "expected_version": version, **changes},
    )


def test_read_and_approval_cannot_use_ingress_token(workbench) -> None:  # type: ignore[no-untyped-def]
    item = _create(workbench)
    assert workbench.get("/api/workbench", headers=INGRESS).status_code == 403
    assert workbench.get(f"/api/workbench/items/{item}", headers=INGRESS).status_code == 403
    response = workbench.patch(
        f"/api/workbench/items/{item}",
        headers=INGRESS,
        json={"action": "approve", "expected_version": 1, "owner_name": "測試負責角色"},
    )
    assert response.status_code == 403
    assert workbench.post("/api/workbench/intake", headers=OPS, json=_proposal()).status_code == 403
    workbench.app.state.settings.secretary_ingest_token = ""
    assert (
        workbench.post("/api/workbench/intake", headers=INGRESS, json=_proposal()).status_code
        == 503
    )


def test_intake_is_idempotent_and_cannot_read_existing_task(workbench) -> None:  # type: ignore[no-untyped-def]
    item = _create(workbench)
    responses = workbench.get("/api/workbench?status=PENDING", headers=OPS)
    assert responses.headers["cache-control"] == "private, no-store"
    listed = responses.json()
    assert listed["counts"]["PENDING"] == 1
    draft = listed["items"][0]
    assert draft["status"] == "PENDING"
    assert draft["suggested_owner"] == "倉務窗口"
    assert draft["suggested_due_date"] == "2026-12-12"
    assert draft["owner_name"] is None
    assert draft["due_date"] is None
    assert draft["occurred_at"] == "2026-12-10T00:10:00Z"
    assert _patch(workbench, item, "approve", 1, owner_name="測試主管").status_code == 200
    repeat = workbench.post(
        "/api/workbench/intake", headers=INGRESS, json=_proposal(title="不同草稿標題")
    )
    assert repeat.status_code == 200
    assert repeat.json() == {"id": item, "already_exists": True}
    row = workbench.get(f"/api/workbench/items/{item}", headers=OPS).json()
    assert row["title"] == draft["title"]
    assert row["owner_name"] == "測試主管"
    assert row["due_date"] is None  # Suggested date was not confirmed.
    assert len(row["history"]) == 2


def test_approval_and_task_workflow_with_audit(workbench) -> None:  # type: ignore[no-untyped-def]
    item = _create(workbench)
    assert _patch(workbench, item, "start", 1).status_code == 409
    assert _patch(workbench, item, "approve", 1).status_code == 422
    assigned = _patch(workbench, item, "approve", 1, owner_name="測試主管", due_date="2026-12-12")
    assert assigned.status_code == 200, assigned.text
    expected = assigned.json()
    assert (expected["due_date"], expected["status"], expected["version"]) == (
        "2026-12-12",
        "OPEN",
        2,
    )
    assert [entry["action"] for entry in expected["history"]] == ["approve", "intake"]
    assert _patch(workbench, item, "approve", 1, owner_name="重複").status_code == 409
    assert _patch(workbench, item, "start", 2).json()["status"] == "IN_PROGRESS"
    assert _patch(workbench, item, "block", 3, note="   ").status_code == 422
    assert _patch(workbench, item, "block", 3, note="待外部回覆").json()["status"] == "BLOCKED"
    assert _patch(workbench, item, "complete", 4).status_code == 422
    result = _patch(workbench, item, "complete", 4, note="已確認到貨").json()
    assert result["status"] == "DONE"
    assert result["history"][0]["note"] == "已確認到貨"
    assert result["history"][1]["note"] == "待外部回覆"
    assert _patch(workbench, item, "reopen", 5).json()["status"] == "OPEN"
    edited = _patch(workbench, item, "edit", 6, owner_name="代理人", due_date=None).json()
    assert (edited["owner_name"], edited["due_date"], edited["version"]) == ("代理人", None, 7)
    assert edited["history"][1]["owner_name"] == "測試主管"
    assert edited["history"][1]["due_date"] == "2026-12-12"


def test_dismissal_and_pagination(workbench) -> None:  # type: ignore[no-untyped-def]
    one = _create(workbench, "first")
    two = _create(workbench, "second")
    assert _patch(workbench, one, "dismiss", 1).json()["status"] == "DISMISSED"
    assert _patch(workbench, one, "approve", 2, owner_name="不應指派").status_code == 409
    first = workbench.get("/api/workbench?limit=1", headers=OPS).json()
    second = workbench.get("/api/workbench?limit=1&offset=1", headers=OPS).json()
    assert [first["items"][0]["id"], second["items"][0]["id"]] == [two, one]
    assert first["has_more"] and not second["has_more"]
    assert first["counts"]["DISMISSED"] == first["counts"]["PENDING"] == 1
    assert workbench.get("/api/workbench?status=OPEN", headers=OPS).json()["items"] == []


@pytest.mark.parametrize(
    ("source", "url"),
    [
        ("LINE", "https://drive.google.com/open?id=synthetic12345"),
        ("GMAIL", "https://mail.google.com/mail/u/0/?authuser=fake@example.test#all/synthetic123"),
        ("GMAIL", "https://mail.google.com.evil.example/mail/u/0/#all/synthetic123"),
        ("PLAUD", "https://person@docs.google.com/document/d/synthetic123/edit"),
        ("CALENDAR", "javascript:alert(1)"),
        ("CALENDAR", "https://calendar.google.com/calendar/event?eid=synthetic123&secret=one"),
    ],
)
def test_rejects_unsafe_or_unapproved_source_links(workbench, source, url) -> None:  # type: ignore[no-untyped-def]
    r = workbench.post(
        "/api/workbench/intake", headers=INGRESS, json=_proposal(source_type=source, source_url=url)
    )
    assert r.status_code == 422


def test_ingress_masks_contact_and_keeps_canonical_source(workbench) -> None:  # type: ignore[no-untyped-def]
    url = "https://mail.google.com/mail/u/0/#all/synthetic123"
    item = _create(
        workbench,
        source_type="GMAIL",
        source_url=url,
        context="假資料聯絡 testing@example.test 或 0912-345-678。 https://example.test/no",
    )
    card = workbench.get(f"/api/workbench/items/{item}", headers=OPS).json()
    assert card["source_url"] == url
    assert "testing@" not in card["context"]
    assert "0912" not in card["context"]
    assert "https://" not in card["context"]
    assert "[Email 已遮蔽]" in card["context"]
    assert "[手機已遮蔽]" in card["context"]


def test_priority_is_applied_before_pagination(workbench) -> None:  # type: ignore[no-untyped-def]
    pending = _create(workbench, "pending")
    late = _create(workbench, "late")
    future = _create(workbench, "future")
    late_task = _patch(workbench, late, "approve", 1, owner_name="主管", due_date="2000-01-01")
    assert late_task.status_code == 200
    next_task = _patch(workbench, future, "approve", 1, owner_name="主管", due_date="2099-01-01")
    assert next_task.status_code == 200
    assert _patch(workbench, future, "block", 2, note="假資料").status_code == 200
    ordered = workbench.get("/api/workbench?limit=2", headers=OPS).json()
    assert [row["id"] for row in ordered["items"]] == [pending, late]
    assert ordered["has_more"]
