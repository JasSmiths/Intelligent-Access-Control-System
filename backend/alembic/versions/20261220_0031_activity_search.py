"""Index literal sources, formatted plates and recorded visitor names for Activity."""

from alembic import op

revision = "20261220_0031"
down_revision = "20261212_0030"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE INDEX ix_access_events_activity ON access_events USING gin (
            upper(regexp_replace(registration_number, '[^A-Za-z0-9]', '', 'g')) gin_trgm_ops,
            source gin_trgm_ops
        )
    """)
    op.execute("""
        CREATE INDEX ix_access_events_visitor_name ON access_events
        USING gin ((raw_payload #>> '{visitor_pass,visitor_name}') gin_trgm_ops)
        WHERE jsonb_typeof(raw_payload #> '{visitor_pass,visitor_name}') = 'string'
    """)


def downgrade() -> None:
    op.drop_index("ix_access_events_visitor_name", table_name="access_events")
    op.drop_index("ix_access_events_activity", table_name="access_events")
