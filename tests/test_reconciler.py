import hashlib
import hmac
import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from hookitagain.crypto import encrypt_secret
from hookitagain.db.models import (
    Delivery,
    Destination,
    Event,
    OutboxJob,
    Profile,
    Project,
    Source,
    SourceSecret,
)
from hookitagain.db.session import get_engine
from hookitagain.ingest import handler as ingest_handler
from hookitagain.ingest.handler import ingest
from hookitagain.reconciler import handler as reconciler_handler
from hookitagain.reconciler.handler import handle
from hookitagain.settings import LambdaSettings, get_settings


def _database_host() -> str | None:
    raw = os.environ.get("DATABASE_URL")
    if not raw:
        try:
            raw = str(get_settings().database_url)
        except Exception:
            return None
    return urlparse(raw).hostname


@pytest.fixture(scope="session")
def migrated_local_db() -> None:
    host = _database_host()
    if host not in {"localhost", "127.0.0.1"}:
        pytest.skip("reconciler tests use local or CI postgres")
    command.upgrade(Config("alembic.ini"), "head")


def _lambda_settings() -> LambdaSettings:
    return LambdaSettings(
        database_url=os.environ.get("DATABASE_URL") or str(get_settings().database_url),
        secret_encryption_key=(
            os.environ.get("SECRET_ENCRYPTION_KEY")
            or get_settings().secret_encryption_key.get_secret_value()
        ),
        delivery_queue_url="https://sqs.us-east-1.amazonaws.com/123/hookitagain-delivery",
    )


def _seed_pending_job(  # OutboxJob pending, created_at and release_after set by the caller
    *,
    created_at: datetime,
    release_after: datetime,
) -> uuid.UUID:
    now = datetime.now(timezone.utc)
    user_id = uuid.uuid4()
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
            name="generic",
            provider="generic_hmac",
            destination_id=destination.id,
            created_at=now,
        )
        session.add(source)
        session.flush()
        event = Event(
            project_id=project.id,
            source_id=source.id,
            provider_delivery_id=str(uuid.uuid4()),
            event_type="ping",
            content_type="application/json",
            body=b'{"ok":true}',
            byte_size=11,
            status="accepted",
            correlation_id=uuid.uuid4(),
            accepted_at=now,
        )
        session.add(event)
        session.flush()
        delivery = Delivery(
            project_id=project.id,
            event_id=event.id,
            destination_id=destination.id,
            status="queued",
            release_after=release_after,
            created_at=now,
            updated_at=now,
        )
        session.add(delivery)
        session.flush()
        outbox = OutboxJob(
            project_id=project.id,
            delivery_id=delivery.id,
            status="pending",
            release_after=release_after,
            created_at=created_at,
        )
        session.add(outbox)
        session.commit()
        return outbox.id


def _sign(secret: str, raw_body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _seed_event(  # Profile through Event. secret set means SourceSecret for later ingest.
    *,
    accepted_at: datetime,
    status: str = "accepted",
    body: bytes | None = b'{"ok":true}',
    byte_size: int | None = None,
    purged_at: datetime | None = None,
    secret: str | None = None,
) -> dict:
    now = datetime.now(timezone.utc)
    user_id = uuid.uuid4()
    stored_body = body if status == "accepted" else None
    stored_purged_at = purged_at if status == "payload_purged" else None
    stored_byte_size = byte_size
    if stored_byte_size is None:
        stored_byte_size = len(body) if body is not None else 0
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
            name="generic",
            provider="generic_hmac",
            destination_id=destination.id,
            created_at=now,
        )
        session.add(source)
        session.flush()
        if secret is not None:
            session.add(
                SourceSecret(
                    source_id=source.id,
                    project_id=project.id,
                    ciphertext=encrypt_secret(secret),
                    created_at=now,
                )
            )
        event = Event(
            project_id=project.id,
            source_id=source.id,
            provider_delivery_id=str(uuid.uuid4()),
            event_type="ping",
            content_type="application/json",
            body=stored_body,
            byte_size=stored_byte_size,
            status=status,
            correlation_id=uuid.uuid4(),
            accepted_at=accepted_at,
            purged_at=stored_purged_at,
        )
        session.add(event)
        session.commit()
        return {
            "event_id": event.id,
            "source_id": source.id,
            "byte_size": stored_byte_size,
            "purged_at": stored_purged_at,
        }


# overdue pending job
# mock SendMessage, created_at 60s ago, release_after due
# OutboxJob enqueued, that job id was sent
def test_overdue_pending_job_is_enqueued(
    migrated_local_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[uuid.UUID] = []
    monkeypatch.setattr(
        reconciler_handler,
        "_send_outbox_message",
        lambda queue_url, outbox_job_id: sent.append(outbox_job_id),
    )
    monkeypatch.setattr(reconciler_handler, "get_lambda_settings", _lambda_settings)
    now = datetime.now(timezone.utc)
    job_id = _seed_pending_job(
        created_at=now - timedelta(seconds=60),
        release_after=now - timedelta(seconds=60),
    )
    handle({}, None)
    with Session(get_engine()) as session:
        job = session.get(OutboxJob, job_id)
    assert job is not None
    assert job.status == "enqueued"
    assert job_id in sent


# created_at inside the 30s grace window
# mock SendMessage, release_after due
# still pending, SendMessage not called
def test_fresh_pending_job_is_left_alone(
    migrated_local_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[uuid.UUID] = []
    monkeypatch.setattr(
        reconciler_handler,
        "_send_outbox_message",
        lambda queue_url, outbox_job_id: sent.append(outbox_job_id),
    )
    monkeypatch.setattr(reconciler_handler, "get_lambda_settings", _lambda_settings)
    now = datetime.now(timezone.utc)
    job_id = _seed_pending_job(created_at=now, release_after=now)
    handle({}, None)
    with Session(get_engine()) as session:
        job = session.get(OutboxJob, job_id)
    assert job is not None
    assert job.status == "pending"
    assert job_id not in sent


# release_after in the future
# mock SendMessage, created_at 60s ago
# still pending
def test_future_release_is_left_alone(
    migrated_local_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[uuid.UUID] = []
    monkeypatch.setattr(
        reconciler_handler,
        "_send_outbox_message",
        lambda queue_url, outbox_job_id: sent.append(outbox_job_id),
    )
    monkeypatch.setattr(reconciler_handler, "get_lambda_settings", _lambda_settings)
    now = datetime.now(timezone.utc)
    job_id = _seed_pending_job(
        created_at=now - timedelta(seconds=60),
        release_after=now + timedelta(seconds=600),
    )
    handle({}, None)
    with Session(get_engine()) as session:
        job = session.get(OutboxJob, job_id)
    assert job is not None
    assert job.status == "pending"
    assert job_id not in sent


# SendMessage raises
# overdue pending job, leave pending with last_error
def test_send_failure_leaves_pending(
    migrated_local_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(queue_url: str, outbox_job_id: uuid.UUID) -> None:
        raise RuntimeError("sqs down")

    monkeypatch.setattr(reconciler_handler, "_send_outbox_message", boom)
    monkeypatch.setattr(reconciler_handler, "get_lambda_settings", _lambda_settings)
    now = datetime.now(timezone.utc)
    job_id = _seed_pending_job(
        created_at=now - timedelta(seconds=90),
        release_after=now - timedelta(seconds=90),
    )
    handle({}, None)
    with Session(get_engine()) as session:
        job = session.get(OutboxJob, job_id)
    assert job is not None
    assert job.status == "pending"
    assert job.last_error is not None


# accepted Event, accepted_at 8 days ago
# mock SendMessage
# payload_purged, body gone, byte_size kept, purged_at set
def test_old_accepted_event_is_purged(
    migrated_local_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        reconciler_handler,
        "_send_outbox_message",
        lambda queue_url, outbox_job_id: None,
    )
    monkeypatch.setattr(reconciler_handler, "get_lambda_settings", _lambda_settings)
    now = datetime.now(timezone.utc)
    raw_body = b'{"ok":true}'
    seeded = _seed_event(accepted_at=now - timedelta(days=8), body=raw_body)
    handle({}, None)
    with Session(get_engine()) as session:
        event = session.get(Event, seeded["event_id"])
    assert event is not None
    assert event.status == "payload_purged"
    assert event.body is None
    assert event.purged_at is not None
    assert event.byte_size == len(raw_body)


# accepted Event, accepted_at 1 day ago
# still accepted, body present
def test_recent_accepted_event_is_left_alone(
    migrated_local_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        reconciler_handler,
        "_send_outbox_message",
        lambda queue_url, outbox_job_id: None,
    )
    monkeypatch.setattr(reconciler_handler, "get_lambda_settings", _lambda_settings)
    now = datetime.now(timezone.utc)
    raw_body = b'{"ok":true}'
    seeded = _seed_event(accepted_at=now - timedelta(days=1), body=raw_body)
    handle({}, None)
    with Session(get_engine()) as session:
        event = session.get(Event, seeded["event_id"])
    assert event is not None
    assert event.status == "accepted"
    assert event.body == raw_body
    assert event.purged_at is None


# already payload_purged
# purged_at not rewritten
def test_already_purged_event_is_left_alone(
    migrated_local_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        reconciler_handler,
        "_send_outbox_message",
        lambda queue_url, outbox_job_id: None,
    )
    monkeypatch.setattr(reconciler_handler, "get_lambda_settings", _lambda_settings)
    original_purged_at = datetime(2020, 1, 1, tzinfo=timezone.utc)
    seeded = _seed_event(
        accepted_at=original_purged_at,
        status="payload_purged",
        body=None,
        byte_size=11,
        purged_at=original_purged_at,
    )
    handle({}, None)
    with Session(get_engine()) as session:
        event = session.get(Event, seeded["event_id"])
    assert event is not None
    assert event.status == "payload_purged"
    assert event.body is None
    assert event.purged_at == original_purged_at


# overdue pending job plus accepted Event 8 days ago
# same handle: job enqueued, old Event purged
def test_purge_and_enqueue_in_same_handle(
    migrated_local_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[uuid.UUID] = []
    monkeypatch.setattr(
        reconciler_handler,
        "_send_outbox_message",
        lambda queue_url, outbox_job_id: sent.append(outbox_job_id),
    )
    monkeypatch.setattr(reconciler_handler, "get_lambda_settings", _lambda_settings)
    now = datetime.now(timezone.utc)
    job_id = _seed_pending_job(
        created_at=now - timedelta(seconds=60),
        release_after=now - timedelta(seconds=60),
    )
    seeded = _seed_event(accepted_at=now - timedelta(days=8))
    handle({}, None)
    with Session(get_engine()) as session:
        job = session.get(OutboxJob, job_id)
        event = session.get(Event, seeded["event_id"])
    assert job is not None
    assert job.status == "enqueued"
    assert job_id in sent
    assert event is not None
    assert event.status == "payload_purged"
    assert event.body is None


# old accepted Event fills the retained-byte cap
# ingest is 429 storage_admission_denied until reconciler purges it
def test_purge_frees_retained_payload_budget(
    migrated_local_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        reconciler_handler,
        "_send_outbox_message",
        lambda queue_url, outbox_job_id: None,
    )
    monkeypatch.setattr(
        ingest_handler,
        "_send_outbox_message",
        lambda queue_url, outbox_job_id: None,
    )
    monkeypatch.setattr(reconciler_handler, "get_lambda_settings", _lambda_settings)
    now = datetime.now(timezone.utc)
    old_body = b"01234567890123456789"
    secret = "source-secret"
    seeded = _seed_event(
        accepted_at=now - timedelta(days=8),
        body=old_body,
        secret=secret,
    )
    with Session(get_engine()) as session:
        retained = session.scalar(
            select(func.coalesce(func.sum(Event.byte_size), 0)).where(
                Event.status == "accepted"
            )
        )
    monkeypatch.setattr(ingest_handler, "RETAINED_PAYLOAD_BUDGET_BYTES", int(retained))
    raw_body = b'{"ok":true}'
    with Session(get_engine()) as session:
        denied = ingest(
            seeded["source_id"],
            raw_body,
            "deliv-budget-denied",
            _sign(secret, raw_body),
            None,
            "application/json",
            session,
            _lambda_settings(),
        )
    assert denied["statusCode"] == 429
    assert json.loads(denied["body"])["error"]["code"] == "storage_admission_denied"

    handle({}, None)

    with Session(get_engine()) as session:
        accepted = ingest(
            seeded["source_id"],
            raw_body,
            "deliv-budget-ok",
            _sign(secret, raw_body),
            None,
            "application/json",
            session,
            _lambda_settings(),
        )
    assert accepted["statusCode"] == 202
