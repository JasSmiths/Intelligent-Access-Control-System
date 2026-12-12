"""Upgrade the previous schema with populated access, alert and notification history."""

import asyncio
import json
import uuid

import pytest
from test_feature_retirement import connection, scratch as scratch
import test_schema_contract as schema


@pytest.mark.asyncio
async def test_chart_upgrade_is_inert_and_preserves_history(scratch):
    assert await asyncio.to_thread(schema.migrate, scratch.name, "upgrade", "20261119_0023",
                                   scratch.output, "before")
    # Existing registrations can collide after normalisation. Neither may be discarded.
    trigger = "leaderboard_overtake"
    event_id = uuid.uuid4()
    client = await connection(scratch.name)
    try:
        await client.execute("""
            INSERT INTO vehicles (id, registration_number, is_active)
            VALUES (gen_random_uuid(), 'SYN 123', true), (gen_random_uuid(), 'SYN123', false)
        """)
        await client.execute("""
            INSERT INTO access_events (id, registration_number, direction, decision, confidence, source,
                                       occurred_at, timing_classification)
            VALUES ($1, 'SYN123', 'ENTRY', 'DENIED', 1, 'synthetic', now(), 'UNKNOWN')
        """, event_id)
        await client.execute("""
            INSERT INTO anomalies (id, event_id, anomaly_type, severity, message)
            VALUES (gen_random_uuid(), $1, 'UNAUTHORIZED_PLATE', 'WARNING', 'Synthetic denial')
        """, event_id)
        await client.executemany("""
            INSERT INTO notification_rules
                (id, name, trigger_event, is_active, conditions, actions, created_at, updated_at)
            VALUES (gen_random_uuid(), $1, $2, $3, '[]', '[{"type":"in_app"}]', now(), now())
        """, [("old", trigger, True), ("inactive", trigger, False), ("keep", "authorized_entry", True)])
        for subject, status, states in [
            ("pending", "queued", ["pending"]),
            ("uncertain", "processing", ["accepted", "attempting", "pending"]),
            ("complete", "provider_accepted", ["accepted"]),
            ("unrelated", "queued", ["pending"]),
            ("context", "queued", []),
        ]:
            await client.execute("""
                INSERT INTO notification_runs
                    (id, trigger_event, subject, severity, status, context, delivery_plan,
                     claim_token, recovery_version, delivered_count, failed_count, skipped_count,
                     failures, skipped_reasons, queued_at, created_at, updated_at)
                VALUES ($1, $2, $3, 'info', $4, $5, $6, $7, 1, $8, 0, 0, '[]', '[]', now(), now(), now())
            """, uuid.uuid4(), "authorized_entry" if subject in {"unrelated", "context"} else trigger,
                subject, status, '{"leaderboard_origin":{}}' if subject == "context" else '{}',
                json.dumps([{"state": state} for state in states]) if states else None,
                uuid.uuid4() if status == "processing" else None, states.count("accepted"))
        preserved = await client.fetch(
            "SELECT * FROM notification_runs WHERE subject IN ('complete','unrelated') ORDER BY id")
    finally:
        await client.close()
    assert await asyncio.to_thread(schema.migrate, scratch.name, "upgrade", "20261212_0028",
                                   scratch.output, "after")
    client = await connection(scratch.name)
    try:
        assert await client.fetchval("""
            SELECT to_regclass('leaderboard_state') IS NULL AND to_regclass('access_chart_dirty_state') IS NULL
        """)
        assert await client.fetchval("""
            SELECT count(*) FROM vehicles WHERE upper(regexp_replace(registration_number, '[^A-Za-z0-9]', '', 'g')) = 'SYN123'
        """) == 2
        assert await client.fetchval("""
            SELECT a.message FROM anomalies a JOIN access_events e ON e.id = a.event_id
             WHERE e.id = $1 AND e.decision = 'DENIED' AND e.registration_number = 'SYN123'
        """, event_id) == "Synthetic denial"
        assert await client.fetchval("""
            SELECT to_regclass('ix_device_command_access_event') IS NOT NULL
               AND to_regclass('ix_access_events_search') IS NOT NULL
               AND to_regclass('ix_anomalies_search') IS NOT NULL
               AND to_regclass('ux_attention_rule') IS NOT NULL
               AND to_regclass('ix_vehicles_normalized_plate') IS NOT NULL
        """)
        assert dict(await client.fetch("SELECT name, is_active FROM notification_rules")) == {
            "old": False, "inactive": False, "keep": True}
        assert await client.fetch(
            "SELECT * FROM notification_runs WHERE subject IN ('complete','unrelated') ORDER BY id") == preserved
        runs = {row["subject"]: row for row in await client.fetch("SELECT * FROM notification_runs")}
        assert runs["pending"]["status"] == runs["context"]["status"] == "skipped"
        assert runs["pending"]["skipped_count"] == 1
        interrupted = runs["uncertain"]
        assert interrupted["status"] == "review_required" and interrupted["claim_token"] is None
        assert interrupted["delivered_count"] == 1 and interrupted["skipped_count"] == 1
        assert [item["state"] for item in json.loads(interrupted["delivery_plan"])] == [
            "accepted", "attempting", "skipped"]
        assert await client.fetchval("""
            SELECT count(*) FROM audit_logs WHERE metadata->>'feature' = 'top_charts'
        """) == 4
    finally:
        await client.close()
