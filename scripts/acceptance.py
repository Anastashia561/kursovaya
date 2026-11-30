"""Capture actual HTTP replies for manual assessment in the isolated lab."""

import json
from datetime import datetime, timezone
from pathlib import Path

import httpx

from scripts.observe import APP, forwards, ready


def main():
    result_dir = Path("test-results")
    result_dir.mkdir(exist_ok=True)
    cases = (
        ("normal", "application/json"),
        ("outside_policy", "application/octet-stream"),
        ("normal_after_refusal", "application/json"),
    )
    replies = []
    with forwards(result_dir), httpx.Client(timeout=10, trust_env=False) as client:
        ready(client, APP + "/healthz")
        for name, media in cases:
            outgoing = {"media": media, "data": {"note": "manual acceptance"}}
            reply = client.post(APP + "/api/v1/send", json=outgoing)
            replies.append(
                {
                    "case": name,
                    "at_utc": datetime.now(timezone.utc).isoformat(),
                    "request": outgoing,
                    "status": reply.status_code,
                    "content_type": reply.headers.get("content-type"),
                    "body": reply.text,
                }
            )
    raw = json.dumps(replies, ensure_ascii=False, indent=2)
    (result_dir / "operator-acceptance.json").write_text(raw, encoding="utf-8")
    print(raw)


if __name__ == "__main__":
    main()
