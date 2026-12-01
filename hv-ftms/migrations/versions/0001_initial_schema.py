"""Initial schema (accounts, transfers, ledger, outbox, audit, reporting)

Revision ID: 0001
Revises:

The baseline creates the tables from the model metadata as they exist at release 1.0.
All FUTURE schema changes should be generated as normal incremental migrations:

    alembic revision --autogenerate -m "describe change"
    alembic upgrade head
"""
from alembic import op

from app import models  # noqa: F401
from app.database import Base

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    Base.metadata.create_all(bind=op.get_bind())


def downgrade() -> None:
    Base.metadata.drop_all(bind=op.get_bind())
