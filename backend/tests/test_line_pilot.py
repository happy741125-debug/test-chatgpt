from copy import deepcopy

from fastapi.testclient import TestClient
from test_line_webhook import count, line_payload, signed_request

from app.core.config import Settings
from app.db import Database
from app.main import create_app
from app.models import Attachment, Channel, Message, ProcessingJob, RawEvent
from app.queue import InMemoryJobQueue


def test_pilot_persists_only_the_allowed_groups_text_and_protects_summary() -> None:
    group_id = "C" + "1" * 32
    settings = Settings(
        app_env="test",
        database_url="sqlite+pysqlite:///:memory:",
        line_channel_secret="test-channel-secret",
        line_pilot_enabled=True,
        line_pilot_group_id=group_id,
        line_pilot_report_token="fixture-pilot-report-token",
        auto_create_schema=True,
    )
    database = Database(settings.database_url)
    queue = InMemoryJobQueue()
    app = create_app(settings=settings, database=database, queue=queue)
    payload = line_payload()
    valid = payload["events"][0]
    valid["source"]["groupId"] = group_id
    valid["message"]["text"] = "【淡水倉收訊測試】不含實際營運資料"
    forbidden = deepcopy(valid)
    forbidden["source"]["groupId"] = "C" + "2" * 32
    forbidden["webhookEventId"] = "other-event"
    forbidden["message"]["id"] = "other-message"
    photo = deepcopy(valid)
    photo["message"] = {"type": "image", "id": "photo"}
    photo["webhookEventId"] = "photo-event"
    try:
        with TestClient(app) as client:
            result = signed_request(client, {"events": [forbidden, photo, valid]})
            assert result.status_code == 200
            assert result.json()["messages_created"] == 1
            assert count(database, RawEvent) == 1
            assert count(database, Message) == 1
            assert count(database, Attachment) == 0
            assert count(database, Channel) == 1
            assert count(database, ProcessingJob) == 1
            assert signed_request(client, {"events": [valid]}).json()["events_duplicate"] == 1
            settings.line_pilot_group_id = ""
            assert signed_request(client, {"events": [valid]}).json()["events_accepted"] == 0
            assert client.get("/api/line-pilot/updates").status_code == 404
            settings.line_pilot_group_id = group_id
            assert client.get("/api/line-pilot/updates").status_code == 404
            authorized = client.get(
                "/api/line-pilot/updates",
                headers={"X-Line-Pilot-Token": "fixture-pilot-report-token"},
            )
            assert authorized.status_code == 200
            assert set(authorized.json()) == {"last_message", "probe", "cards"}
            assert authorized.json()["last_message"]
            assert authorized.json()["cards"] == []
            assert "text" not in authorized.text
    finally:
        database.engine.dispose()


def test_diagnostic_only_records_exact_owner_probe_without_ingesting_outside_group():
    settings = Settings(
        app_env="test",
        database_url="sqlite+pysqlite:///:memory:",
        line_channel_secret="test-channel-secret",
        line_pilot_enabled=True,
        line_pilot_group_id="C" + "1" * 32,
        line_pilot_report_token="fixture-pilot-report-token",
        line_pilot_probe_owner_id="U" + "1" * 32,
        auto_create_schema=True,
    )
    database = Database(settings.database_url)
    queue = InMemoryJobQueue()
    app = create_app(settings=settings, database=database, queue=queue)
    event = line_payload()["events"][0]
    event["source"]["groupId"] = "C" + "2" * 32
    event["message"]["text"] = "【淡水倉收訊測試】"
    report = {"X-Line-Pilot-Token": "fixture-pilot-report-token"}
    try:
        with TestClient(app) as client:
            signed_request(client, {"events": [event]})
            assert client.get("/api/line-pilot/probe-diagnostic", headers=report).json() == {
                "at": None
            }
            event["source"]["userId"] = settings.line_pilot_probe_owner_id
            signed_request(client, {"events": [event]})
            assert client.get("/api/line-pilot/probe-diagnostic").status_code == 404
            d = client.get("/api/line-pilot/probe-diagnostic", headers=report).json()
            assert d["candidate_id"] == event["source"]["groupId"]
            assert d["matches"] is False
            assert "text" not in d and "user_id" not in d
            assert count(database, RawEvent) == 0
            assert count(database, Message) == 0
    finally:
        database.engine.dispose()


def test_signed_discovery_does_not_ingest_and_expansion_is_exact(monkeypatch):
    from app.line import pilot

    primary, second, unknown = ("C" + n * 32 for n in "123")
    settings = Settings(
        app_env="test",
        database_url="sqlite+pysqlite:///:memory:",
        line_channel_secret="test-channel-secret",
        line_channel_access_token="fixture-line-access-token",
        line_pilot_enabled=True,
        line_pilot_group_id=primary,
        line_pilot_discover_group_name='["Fixture A", "Fixture B"]',
        line_pilot_report_token="fixture-pilot-report-token",
        auto_create_schema=True,
    )
    database = Database(settings.database_url)
    app = create_app(settings=settings, database=database, queue=InMemoryJobQueue())
    report = {"X-Line-Pilot-Token": "fixture-pilot-report-token"}
    calls = []

    class Client:
        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def get(self, url, *, headers):
            assert headers == {"Authorization": "Bearer fixture-line-access-token"}
            calls.append(url)
            gid = url.split("/")[-2]
            return pilot.httpx.Response(
                200, request=pilot.httpx.Request("GET", url),
                json={"groupId": gid, "groupName": "Fixture A" if gid == second else "Other"},
            )

    monkeypatch.setattr(pilot.httpx, "AsyncClient", Client)
    event = line_payload()["events"][0]
    event["source"]["groupId"] = second
    outsider = deepcopy(event)
    outsider["source"]["groupId"] = unknown
    outsider["message"]["id"] = "unknown-message"
    outsider["webhookEventId"] = "unknown-event"
    try:
        with TestClient(app) as client:
            assert client.post("/webhooks/line", json={"events": [event]}).status_code == 401
            assert calls == []
            assert signed_request(
                client, {"events": [event, outsider]}
            ).json()["events_accepted"] == 0
            assert count(database, RawEvent) == 0
            assert not client.get("/api/line-pilot/updates", headers=report).json()["last_message"]
            assert client.get("/api/line-pilot/group-discovery").status_code == 404
            found = client.get("/api/line-pilot/group-discovery", headers=report).json()
            assert found["lookup_status"] == 200
            assert not found["groups"][1]["candidates"]
            assert [g["id"] for g in found["groups"][0]["candidates"]] == [second]
            assert outsider["message"]["text"] not in str(found)
            assert len(calls) == 2
            settings.line_pilot_extra_group_ids = second
            assert signed_request(
                client, {"events": [event, outsider]}
            ).json()["messages_created"] == 1
            assert count(database, RawEvent) == 1
            assert not client.get("/api/line-pilot/updates", headers=report).json()["last_message"]
            second_feed = client.get(
                "/api/line-pilot/updates", params={"group_id": second}, headers=report
            )
            assert second_feed.json()["last_message"]
            assert client.get(
                "/api/line-pilot/updates", params={"group_id": unknown}, headers=report
            ).status_code == 404
            settings.line_pilot_extra_group_ids = "invalid"
            assert signed_request(client, {"events": [event]}).json()["events_accepted"] == 0
    finally:
        database.engine.dispose()
