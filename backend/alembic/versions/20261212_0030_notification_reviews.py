"""Surface uncertain current-format deliveries once, without any delivery work."""

import uuid

import sqlalchemy as sa
from alembic import op

revision = "20261212_0030"
down_revision = "20261212_0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    # Match the durable Problem.NOTIFICATION identity, including resolved alerts.
    # Pre-journal history and retired chart work stay in the delivery archive.
    rows = db.execute(sa.text("""
        SELECT id, coalesce(finished_at, queued_at) AS stamp FROM notification_runs
        WHERE status = 'review_required' AND recovery_version = 1
          AND trigger_event <> 'leaderboard_overtake'
          AND NOT (context ? 'leaderboard_origin')
          AND context->>'event_type' IS DISTINCT FROM 'leaderboard_overtake'
        ORDER BY id
    """))
    for batch in rows.partitions(200):
        db.execute(sa.text("""
            INSERT INTO anomalies (id, anomaly_type, severity, message, context, created_at, updated_at)
            VALUES (:id, 'OPERATIONAL', 'WARNING', 'A notification needs review.',
                    jsonb_build_object('problem', 'notification', 'origin_id', CAST(:origin AS text)),
                    :stamp, :stamp)
            ON CONFLICT (id) DO NOTHING
        """), [
            {"id": uuid.uuid5(row.id, "needs_attention.notification"), "origin": str(row.id), "stamp": row.stamp}
            for row in batch
        ])


def downgrade() -> None:
    # The previous revision understands operational alerts. Preserve any review decisions.
    pass
