"""Include inactive identities in exact matching to prevent visitor fallback."""

from alembic import op
import sqlalchemy as sa

revision = "20261212_0024"
down_revision = "20261119_0023"
branch_labels = None
depends_on = None

_PLATE = sa.text("upper(regexp_replace(registration_number, '[^A-Za-z0-9]', '', 'g'))")


def upgrade() -> None:
    op.create_index("ix_vehicles_normalized_plate", "vehicles", [_PLATE])
    op.drop_index("ix_vehicles_normalized_active_plate", table_name="vehicles")


def downgrade() -> None:
    op.create_index("ix_vehicles_normalized_active_plate", "vehicles", [_PLATE],
                    postgresql_where=sa.text("is_active IS TRUE"))
    op.drop_index("ix_vehicles_normalized_plate", table_name="vehicles")
