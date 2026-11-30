import json
import httpx
from fastapi import FastAPI, Response
from pydantic import BaseModel, Field
from common.config import Settings
from common.health import add_health
from common.models import Record
from sqlalchemy import select
from prometheus_client import CollectorRegistry, Counter, CONTENT_TYPE_LATEST, generate_latest


PROBE_DATA = {"message": "synthetic monitoring sample"}
PROBE_BYTES = len(json.dumps(PROBE_DATA, separators=(",", ":")).encode("utf-8"))
PROBE_HOST = "external-service.external.svc.cluster.local"
PROBE_TYPES = {"application/json": "allow", "application/octet-stream": "deny"}


def probe_result(response):
    if response.status_code == 403:
        return "blocked"
    if response.status_code == 200:
        try:
            body = response.json()
        except ValueError:
            return "error"
        if (
            isinstance(body, dict)
            and body.get("accepted") is True
            and body.get("service") == "external-fixture"
            and body.get("bytes") == PROBE_BYTES
        ):
            return "delivered"
    return "error"


class Outgoing(BaseModel):
    host: str = Field(
        default="external-service.external.svc.cluster.local",
        pattern=r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$",
    )
    data: dict
    media: str = Field(default="application/json", max_length=100)


def send_request(cfg, data, client):
    body = json.dumps(
        data.data, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    return client.post(
        f"{cfg.gateway_url}/ext/{data.host}/echo",
        content=body,
        headers={
            "Content-Type": data.media,
            "Content-Length": str(len(body)),
        },
    )


def create_app(cfg=None, sessions=None):
    cfg = cfg or Settings()
    sessions = sessions or cfg.sessions()
    app = FastAPI(title="app-service")
    add_health(app, sessions)
    registry = CollectorRegistry()
    probes = Counter(
        "egress_policy_probe_total",
        "Expected policy decision and response observed for a synthetic lab probe",
        ["expected", "observed"],
        registry=registry,
    )
    for expected in ("allow", "deny"):
        for observed in ("delivered", "blocked", "error"):
            probes.labels(expected, observed)

    @app.get("/metrics", include_in_schema=False)
    def metrics():
        return Response(
            generate_latest(registry),
            headers={"Content-Type": CONTENT_TYPE_LATEST},
        )

    @app.get("/api/v1/records")
    def records():
        with sessions() as db:
            return [
                {"id": r.id, "value": r.value}
                for r in db.scalars(select(Record)).all()
            ]

    @app.post("/api/v1/send")
    def send(data: Outgoing):
        expected = (
            PROBE_TYPES.get(data.media)
            if data.host == PROBE_HOST and data.data == PROBE_DATA
            else None
        )
        try:
            with httpx.Client(timeout=10, trust_env=False) as client:
                response = send_request(cfg, data, client)
        except httpx.HTTPError:
            if expected is not None:
                probes.labels(expected, "error").inc()
            raise
        if expected is not None:
            probes.labels(expected, probe_result(response)).inc()
        return Response(
            response.content,
            status_code=response.status_code,
            media_type=response.headers.get(
                "content-type", "application/json"
            ),
        )

    return app
