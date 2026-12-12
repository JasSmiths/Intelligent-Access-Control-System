"""Index compact registration, source and alert searches without indexing provider data."""

from alembic import op

revision = "20261212_0028"
down_revision = "20261212_0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute("CREATE INDEX ix_access_events_search ON access_events USING gin "
               "(lower(registration_number || ' ' || source) gin_trgm_ops)")
    op.execute("CREATE INDEX ix_anomalies_search ON anomalies USING gin "
               "(lower(message || ' ' || coalesce(context ->> 'registration_number', '')) gin_trgm_ops)")


def downgrade() -> None:
    op.drop_index("ix_anomalies_search", table_name="anomalies")
    op.drop_index("ix_access_events_search", table_name="access_events")
    # An extension may be shared with other objects on this database.
