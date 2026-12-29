import os
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import select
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
)
from hookitagain.db.session import get_engine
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
