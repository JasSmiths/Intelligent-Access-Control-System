"""Retire Top Charts. Preserve workflow definitions and delivery receipts."""

from alembic import op

revision = "20261212_0025"
down_revision = "20261212_0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        WITH disabled AS (
            UPDATE notification_rules SET is_active = false, updated_at = now()
            WHERE trigger_event = 'leaderboard_overtake' AND is_active
            RETURNING id
        )
        INSERT INTO audit_logs (id, category, action, actor, target_entity, target_id,
                                metadata, outcome, level)
        SELECT gen_random_uuid(), 'entity_management', 'system.feature_retirement',
               'schema_retirement', 'NotificationRule', id::text,
               jsonb_build_object('feature', 'top_charts', 'disabled', true), 'success', 'info'
        FROM disabled
    """)
    # A delivery checkpoint can predate the worker's final status update.
    # Leave attempted items intact and never convert uncertainty into success.
    op.execute("""
        WITH work AS (
            SELECT id, delivery_plan, status, recovery_version, delivered_count, failed_count
            FROM notification_runs
            WHERE status IN ('queued', 'processing')
              AND (trigger_event = 'leaderboard_overtake' OR context ? 'leaderboard_origin'
                   OR context->>'event_type' = 'leaderboard_overtake')
            FOR UPDATE
        ), decisions AS (
            SELECT w.id, w.delivery_plan AS original, p.plan, p.pending,
                   CASE WHEN recovery_version IS DISTINCT FROM 1
                             OR (status = 'processing' AND delivery_plan IS NULL)
                             OR (delivery_plan IS NOT NULL AND jsonb_typeof(delivery_plan) <> 'array')
                             OR p.uncertain THEN 'review_required'
                        WHEN delivered_count > 0 OR p.accepted THEN 'provider_accepted'
                        WHEN failed_count > 0 OR p.failed THEN 'failed'
                        ELSE 'skipped' END AS result
            FROM work w CROSS JOIN LATERAL (
                SELECT jsonb_agg(CASE WHEN item->>'state' = 'pending'
                                   THEN item || jsonb_build_object('state', 'skipped',
                                                                  'reason', 'feature_retired')
                                   ELSE item END ORDER BY position) AS plan,
                       count(*) FILTER (WHERE item->>'state' = 'pending') AS pending,
                       bool_or(item->>'state' = 'accepted') AS accepted,
                       bool_or(item->>'state' = 'failed') AS failed,
                       bool_or(coalesce(item->>'state','') NOT IN ('pending','accepted','failed','skipped')
                               OR item->>'review_required' = 'true') AS uncertain
                FROM jsonb_array_elements(CASE WHEN jsonb_typeof(delivery_plan) = 'array'
                                           THEN delivery_plan ELSE '[]' END)
                    WITH ORDINALITY AS items(item, position)
            ) p
        ), retired AS (
            UPDATE notification_runs n SET status = d.result, finished_at = now(), updated_at = now(),
                claim_token = NULL, lease_expires_at = NULL, not_before = NULL,
                delivery_plan = coalesce(d.plan, d.original),
                skipped_count = skipped_count + d.pending,
                skipped_reasons = skipped_reasons || CASE WHEN d.pending > 0 OR d.result = 'skipped'
                    THEN jsonb_build_array('feature_retired') ELSE '[]' END,
                review_reason = CASE WHEN d.result = 'review_required'
                    THEN coalesce(review_reason, 'feature_retired_uncertain') ELSE review_reason END
            FROM decisions d WHERE n.id = d.id RETURNING n.id, n.status
        )
        INSERT INTO audit_logs (id, category, action, actor, target_entity, target_id,
                                metadata, outcome, level)
        SELECT gen_random_uuid(), 'entity_management', 'system.feature_retirement',
               'schema_retirement', 'NotificationRun', id::text,
               jsonb_build_object('feature', 'top_charts', 'status', status),
               CASE WHEN status = 'review_required' THEN 'uncertain' ELSE 'success' END,
               CASE WHEN status = 'review_required' THEN 'warning' ELSE 'info' END
        FROM retired
    """)
    op.drop_table("access_chart_dirty_state")
    op.drop_table("leaderboard_state")


def downgrade() -> None:
    raise RuntimeError("Retired chart state and notification authority cannot be reconstructed.")
