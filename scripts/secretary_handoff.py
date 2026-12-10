"""Post a single redacted secretary proposal; never approve or assign work."""

from __future__ import annotations

import hashlib
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

HUB = "https://huoda-work-intelligence-api.onrender.com/api/workbench/intake"
WORKBENCH = "https://huoda-work-intelligence-dashboard.onrender.com/"
TOKEN_FILE = Path.home() / ".secretary-workbench" / "ingest.token"
MAX_INPUT = 32 * 1024
FIELDS = {
    "title", "context", "source_type", "source_label", "source_url",
    "occurred_at", "suggested_owner", "suggested_due_date",
}
SOURCE_TYPES = {"LINE", "PLAUD", "GMAIL", "CALENDAR"}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def build_payload(value: dict) -> dict:
    if not isinstance(value, dict) or value.keys() - (FIELDS | {"proposal_key"}):
        raise ValueError("unknown payload fields")
    reference = value.get("proposal_key")
    source = value.get("source_type")
    if not isinstance(reference, str) or not re.fullmatch(r"[a-zA-Z0-9:._-]{8,240}", reference):
        raise ValueError("expected stable opaque proposal reference")
    if source not in SOURCE_TYPES:
        raise ValueError("unsupported source")
    output = {key: value[key] for key in FIELDS if key in value}
    output["source_key"] = hashlib.sha256(f"huoda-secretary/v1:{source}:{reference}".encode()).hexdigest()
    return output


def submit(payload: dict, credential: str) -> dict:
    if not re.fullmatch(r"[a-f0-9]{64}", credential):
        raise ValueError("invalid handoff credential")
    request = urllib.request.Request(
        HUB,
        data=json.dumps(payload, ensure_ascii=False).encode(),
        method="POST",
        headers={"Content-Type": "application/json", "X-Secretary-Ingest-Token": credential},
    )
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=45) as response:
            data = json.loads(response.read(4096))
    except urllib.error.HTTPError as exc:
        raise ValueError(f"handoff rejected (HTTP {exc.code})") from None
    except (OSError, json.JSONDecodeError):
        raise ValueError("handoff transport or response error") from None
    item = str(uuid.UUID(data["id"]))
    return {"id": item, "already_exists": data["already_exists"] is True,
            "url": WORKBENCH + "?" + urllib.parse.urlencode({"workbench": item})}


def main() -> None:
    # On the operational cloud computer set argv[1] to its dedicated protected
    # credential file. Do not copy it into the repository or logs.
    try:
        limit = sys.stdin.buffer.read(MAX_INPUT + 1)
        if len(limit) > MAX_INPUT:
            raise ValueError("handoff payload too large")
        payload = build_payload(json.loads(limit))
        path = Path(sys.argv[1]) if len(sys.argv) == 2 else TOKEN_FILE
        credential = path.read_text().strip()
        print(json.dumps(submit(payload, credential), ensure_ascii=False))
    except ValueError as exc:
        # JSON and UUID exceptions can include input. Emit only known-safe reasons.
        reason = str(exc)
        if not re.fullmatch(r"[a-zA-Z ()0-9]{5,80}", reason):
            reason = "handoff input or response invalid"
        print(reason, file=sys.stderr)
        raise SystemExit(1) from None
    except (OSError, KeyError, TypeError):
        print("handoff credential or response unavailable", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
