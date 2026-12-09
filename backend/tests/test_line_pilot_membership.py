"""Integration tests use synthetic signed messages only."""

from copy import deepcopy

from fastapi.testclient import TestClient
from test_line_webhook import count, line_payload, signed_request

from app.core.config import Settings
from app.db import Database
from app.main import create_app
from app.models import Attachment, LinePilotMembership, Message, ProcessingJob, RawEvent
from app.queue import InMemoryJobQueue


def test_only_signed_fresh_bot_joins_admit_new_groups() -> None:
    primary, incoming, outsider = ("C" + n * 32 for n in "123")
    sample = line_payload()["events"][0]
    time = sample["timestamp"]
    settings = Settings(
        app_env="test",
        database_url="sqlite+pysqlite:///:memory:",
        line_channel_secret="test-channel-secret",
        line_pilot_enabled=True,
        line_pilot_group_id=primary,
        line_pilot_report_token="test-report-token",
        line_pilot_auto_join_since_ms=time,
        line_pilot_digest_since_ms=time,
        auto_create_schema=True,
    )
    database = Database(settings.database_url)
    app = create_app(settings=settings, database=database, queue=InMemoryJobQueue())
    report = {"X-Line-Pilot-Token": "test-report-token"}

    def membership(kind, timestamp, group=incoming):
        return {
            "source": {"type": "group", "groupId": group},
            "timestamp": timestamp,
            "type": kind,
            "mode": "active",
        }

    def text(stamp, group=incoming, suffix="", kind="text"):
        event = deepcopy(sample)
        event.update(timestamp=stamp, webhookEventId="event-" + suffix)
        event["source"]["groupId"] = group
        event["message"].update(id="message-" + suffix, type=kind)
        return event

    try:
        with TestClient(app) as client:
            path = "/api/line-pilot/automatic-groups"
            assert client.get(path).status_code == 404
            join = membership("join", time + 10)
            assert client.post("/webhooks/line", json={"events": [join]}).status_code == 401
            assert signed_request(client, {"events": [
                membership("join", time - 1, outsider),
                text(time + 1, incoming, "before"),
                text(time + 1, outsider, "outsider"),
            ]}).json()["messages_created"] == 0
            assert count(database, LinePilotMembership) == 0
            assert signed_request(client, {"events": [
                text(time + 9, incoming, "older"),
                text(time + 12, incoming, "photo", "image"),
                join,
                text(time + 11, incoming, "new"),
                text(time + 12, primary, "manual"),
            ]}).json()["messages_created"] == 2
            assert count(database, RawEvent) == 2
            assert count(database, Attachment) == 0
            assert count(database, Message) == 2
            assert count(database, ProcessingJob) == 1
            delta = "/api/line-pilot/conversation-delta"
            params = {"group_id": incoming, "since": "2020-01-01T00:00:00+00:00"}
            assert client.get(delta, params=params).status_code == 404
            assert client.get(delta, params={**params, "group_id": outsider},
                              headers=report).status_code == 404
            contents = client.get(delta, params=params, headers=report).json()
            assert len(contents["items"]) == 1
            assert client.get(delta, params={**params, **contents["cursor"]},
                              headers=report).json()["items"] == []
            assert client.get(path, headers=report).json() == {
                "enabled": True, "groups": [
                    {"id": incoming, "name": None, "joined_at_ms": time + 10}
                ],
            }
            private = client.get("/api/line-pilot/updates",
                                 params={"group_id": incoming}, headers=report)
            assert private.status_code == 200
            assert private.json()["last_message"] is not None
            assert signed_request(client, {"events": [
                membership("leave", time + 20), join, text(time + 21, incoming, "after-leave"),
            ]}).json()["messages_created"] == 0
            assert client.get(path, headers=report).json()["groups"] == []
            assert client.get("/api/line-pilot/updates",
                              params={"group_id": incoming}, headers=report).status_code == 404
            assert signed_request(client, {"events": [
                membership("join", time + 30), text(time + 29, incoming, "before-rejoin"),
                text(time + 31, incoming, "after-rejoin"),
            ]}).json()["messages_created"] == 1
    finally:
        database.engine.dispose()
