import os
import uuid
from datetime import datetime, timezone
from urllib.parse import urlparse

import jwt
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from hookitagain.api.main import app
from hookitagain.api import routes as api_routes
from hookitagain.crypto import encrypt_secret
from hookitagain.db.models import (
    Delivery,
    DeliveryAttempt,
    Destination,
    Event,
    OutboxJob,
    Profile,
    Project,
    Source,
)
from hookitagain.db.session import get_engine
from hookitagain.settings import get_settings


def _database_host() -> str | None:
    raw = os.environ.get("DATABASE_URL")
    if not raw:
        try:
            raw = str(get_settings().database_url)
        except Exception:
            return None
    return urlparse(raw).hostname


def _auth_header(user_id: uuid.UUID) -> dict[str, str]:
    token = jwt.encode(
        {"sub": str(user_id), "aud": "authenticated"},
        get_settings().supabase_jwt_secret.get_secret_value(),
        algorithm="HS256",
    )
    return {"Authorization": f"Bearer {token}"}


def _insert_profile(user_id: uuid.UUID) -> None:
    with Session(get_engine()) as session:
        session.add(Profile(user_id=user_id, created_at=datetime.now(timezone.utc)))
        session.commit()


@pytest.fixture(scope="session")
def migrated_local_db() -> None:
    host = _database_host()
    if host not in {"localhost", "127.0.0.1"}:
        pytest.skip("replay tests use local or CI postgres")
    command.upgrade(Config("alembic.ini"), "head")


@pytest.fixture
def client(migrated_local_db: None, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    def no_jwks() -> None:
        raise jwt.PyJWKClientError("tests use HS256")

    monkeypatch.setattr("hookitagain.api.auth._jwks_client", no_jwks)
    return TestClient(app)


def _seed_succeeded_delivery(
    *, event_status: str = "accepted"
) -> dict:  # Profile through DeliveryAttempt, original Delivery succeeded
    now = datetime.now(timezone.utc)
    user_id = uuid.uuid4()
    raw_body = b'{"ok":true}'
    with Session(get_engine()) as session:
        session.add(Profile(user_id=user_id, created_at=now))
        project = Project(user_id=user_id, name="lab", created_at=now)
        session.add(project)
        session.flush()
        destination = Destination(
            project_id=project.id,
            name="staging",
            type="https",
            url="https://example.com/hooks",
            signing_secret_ciphertext=encrypt_secret("destination-secret"),
            created_at=now,
        )
        session.add(destination)
        session.flush()
        source = Source(
            project_id=project.id,
            name="billing-webhooks",
            provider="generic_hmac",
            destination_id=destination.id,
            created_at=now,
        )
        session.add(source)
        session.flush()
        body = raw_body if event_status == "accepted" else None
        purged_at = now if event_status == "payload_purged" else None
        event = Event(
            project_id=project.id,
            source_id=source.id,
            provider_delivery_id=f"deliv-{uuid.uuid4()}",
            event_type="push",
            content_type="application/json",
            body=body,
            byte_size=len(raw_body),
            status=event_status,
            correlation_id=uuid.uuid4(),
            accepted_at=now,
            purged_at=purged_at,
        )
        session.add(event)
        session.flush()
        delivery = Delivery(
            project_id=project.id,
            event_id=event.id,
            destination_id=destination.id,
            status="succeeded",
            release_after=now,
            created_at=now,
            updated_at=now,
        )
        session.add(delivery)
        session.flush()
        session.add(
            OutboxJob(
                project_id=project.id,
                delivery_id=delivery.id,
                status="enqueued",
                release_after=now,
                created_at=now,
                enqueued_at=now,
            )
        )
        session.add(
            DeliveryAttempt(
                project_id=project.id,
                delivery_id=delivery.id,
                attempt_number=1,
                http_status=200,
                duration_ms=12,
                error_category=None,
                response_excerpt="ok",
                correlation_id=event.correlation_id,
                completed_at=now,
            )
        )
        session.commit()
        return {
            "user_id": user_id,
            "delivery_id": delivery.id,
            "event_id": event.id,
            "destination_id": destination.id,
        }


# replay of a succeeded Delivery
# mock SendMessage so tests do not call SQS
# 201, new Delivery queued same destination, original succeeded with one attempt
def test_replay_creates_new_delivery_and_leaves_original(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[uuid.UUID] = []
    monkeypatch.setattr(
        api_routes,
        "_send_outbox_message",
        lambda queue_url, outbox_job_id: sent.append(outbox_job_id),
    )
    seeded = _seed_succeeded_delivery()
    headers = _auth_header(seeded["user_id"])

    response = client.post(
        f"/api/deliveries/{seeded['delivery_id']}/replay",
        headers=headers,
    )
    assert response.status_code == 201
    body = response.json()
    assert body["event_id"] == str(seeded["event_id"])
    assert body["destination_id"] == str(seeded["destination_id"])
    assert body["status"] == "queued"
    assert body["replayed_from_delivery_id"] == str(seeded["delivery_id"])
    assert body["id"] != str(seeded["delivery_id"])

    with Session(get_engine()) as session:
        original = session.get(Delivery, seeded["delivery_id"])
        replay = session.get(Delivery, uuid.UUID(body["id"]))
        assert original is not None
        assert original.status == "succeeded"
        assert original.replayed_from_delivery_id is None
        original_attempts = session.scalars(
            select(DeliveryAttempt).where(
                DeliveryAttempt.delivery_id == original.id
            )
        ).all()
        assert len(original_attempts) == 1
        assert original_attempts[0].http_status == 200

        assert replay is not None
        assert replay.event_id == seeded["event_id"]
        assert replay.destination_id == seeded["destination_id"]
        assert replay.status == "queued"
        assert replay.replayed_from_delivery_id == seeded["delivery_id"]
        replay_attempts = session.scalars(
            select(DeliveryAttempt).where(DeliveryAttempt.delivery_id == replay.id)
        ).all()
        assert replay_attempts == []

        job = session.scalars(
            select(OutboxJob).where(OutboxJob.delivery_id == replay.id)
        ).one()
        assert job.status == "enqueued"
        assert sent == [job.id]


# SendMessage raises
# 201 still, OutboxJob pending with last_error, Delivery queued
def test_replay_send_failure_leaves_pending(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(queue_url: str, outbox_job_id: uuid.UUID) -> None:
        raise RuntimeError("sqs down")

    monkeypatch.setattr(api_routes, "_send_outbox_message", boom)
    seeded = _seed_succeeded_delivery()
    headers = _auth_header(seeded["user_id"])

    response = client.post(
        f"/api/deliveries/{seeded['delivery_id']}/replay",
        headers=headers,
    )
    assert response.status_code == 201
    replay_id = uuid.UUID(response.json()["id"])
    with Session(get_engine()) as session:
        job = session.scalars(
            select(OutboxJob).where(OutboxJob.delivery_id == replay_id)
        ).one()
        assert job.status == "pending"
        assert job.last_error is not None


def test_replay_purged_event_is_422(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        api_routes,
        "_send_outbox_message",
        lambda queue_url, outbox_job_id: None,
    )
    seeded = _seed_succeeded_delivery(event_status="payload_purged")
    headers = _auth_header(seeded["user_id"])

    response = client.post(
        f"/api/deliveries/{seeded['delivery_id']}/replay",
        headers=headers,
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"
    with Session(get_engine()) as session:
        deliveries = session.scalars(
            select(Delivery).where(Delivery.event_id == seeded["event_id"])
        ).all()
        assert len(deliveries) == 1


def test_replay_other_users_delivery_is_404(client: TestClient) -> None:
    seeded = _seed_succeeded_delivery()
    other_id = uuid.uuid4()
    _insert_profile(other_id)
    response = client.post(
        f"/api/deliveries/{seeded['delivery_id']}/replay",
        headers=_auth_header(other_id),
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_replay_unknown_delivery_is_404(client: TestClient) -> None:
    user_id = uuid.uuid4()
    _insert_profile(user_id)
    response = client.post(
        f"/api/deliveries/{uuid.uuid4()}/replay",
        headers=_auth_header(user_id),
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
