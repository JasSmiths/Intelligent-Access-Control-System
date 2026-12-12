"""Bind selected Activity reads to immutable garage command origins."""

from alembic import op
import sqlalchemy as sa

revision = "20261212_0026"
down_revision = "20261212_0025"
branch_labels = None
depends_on = None

TABLE = "access_device_command_records"


def upgrade() -> None:
    op.add_column(TABLE, sa.Column("reason_code", sa.String(64), nullable=True))
    op.create_index(
        "ix_device_command_access_event", TABLE,
        [sa.text("(origin_context ->> 'access_event_id')"), "created_at", "id"],
        postgresql_where=sa.text("origin_context IS NOT NULL"),
    )


def downgrade() -> None:
    if op.get_bind().scalar(sa.text(
        "SELECT EXISTS (SELECT 1 FROM access_device_command_records WHERE reason_code IS NOT NULL)"
    )):
        raise RuntimeError("Cannot discard recorded device outcome reasons.")
    op.drop_index("ix_device_command_access_event", table_name=TABLE)
    op.drop_column(TABLE, "reason_code")
