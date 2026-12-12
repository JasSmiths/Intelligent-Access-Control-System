"""Use the alert history for operational incidents and allow one optional rule."""

from alembic import op
import sqlalchemy as sa

revision = "20261212_0027"
down_revision = "20261212_0026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TYPE anomalytype ADD VALUE IF NOT EXISTS 'OPERATIONAL'")
    op.create_index("ix_anomalies_open_type_created", "anomalies",
                    ["anomaly_type", sa.text("created_at DESC"), sa.text("id DESC")],
                    postgresql_where=sa.text("resolved_at IS NULL"))
    op.create_index("ux_attention_rule", "notification_rules", ["trigger_event"], unique=True,
                    postgresql_where=sa.text("trigger_event = 'needs_attention'"))
    op.create_index("ix_recovery_waiting_context", "missed_exit_recovery_attempts", ["action_context_id"],
                    postgresql_where=sa.text("outcome = 'awaiting_resident'"))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text(
        "SELECT EXISTS (SELECT 1 FROM anomalies WHERE anomaly_type::text = 'OPERATIONAL') OR "
        "EXISTS (SELECT 1 FROM notification_rules WHERE trigger_event = 'needs_attention')"
    )):
        raise RuntimeError("Operational alerts and rules require the current schema.")
    op.drop_index("ix_recovery_waiting_context", table_name="missed_exit_recovery_attempts")
    op.drop_index("ix_anomalies_open_type_created", table_name="anomalies")
    op.drop_index("ux_attention_rule", table_name="notification_rules")
    # PostgreSQL has no DROP VALUE. Keep the unused label rather than rewrite alert history.
