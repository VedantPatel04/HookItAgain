"""enable row level security on contract tables

Revision ID: 0002_enable_row_level_security
Revises: 0001_initial_schema
"""

from collections.abc import Sequence

from alembic import op
from sqlalchemy import text

revision: str = "0002_enable_row_level_security"
down_revision: str | None = "0001_initial_schema"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

# contract tables from docs/database.md. not alembic_version.
# ENABLE without FORCE: the table owner (the app role) still sees every row.
# no policies: anon and authenticated see none even if a GRANT is added later.
CONTRACT_TABLES = (
    "profiles",
    "projects",
    "destinations",
    "sources",
    "source_secrets",
    "events",
    "scenario_suites",
    "suite_runs",
    "deliveries",
    "outbox_jobs",
    "delivery_attempts",
    "usage_monthly",
    "usage_global_monthly",
)


def upgrade() -> None:
    for table_name in CONTRACT_TABLES:
        op.execute(text(f"ALTER TABLE public.{table_name} ENABLE ROW LEVEL SECURITY"))


def downgrade() -> None:
    for table_name in reversed(CONTRACT_TABLES):
        op.execute(text(f"ALTER TABLE public.{table_name} DISABLE ROW LEVEL SECURITY"))
