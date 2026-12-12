"""Only current notification uncertainty becomes work. Camera retirement never enables uploads."""
import asyncio
import json
from uuid import uuid4

import pytest
import test_schema_contract as schema
from test_feature_retirement import connection, scratch as scratch

from app.services.attention import Problem


async def upgrade(scratch, revision, label):
    return await asyncio.to_thread(schema.migrate, scratch.name, "upgrade", revision, scratch.output, label)


async def insert_runs(client, rows):
    await client.executemany("""
        INSERT INTO notification_runs
            (id, trigger_event, subject, severity, status, context, delivery_plan,
             recovery_version, delivered_count, failed_count, skipped_count,
             failures, skipped_reasons, queued_at, created_at, updated_at)
        VALUES ($1, $2, 'synthetic', 'info', $3, '{}', '[]', $4, 0, 0, 0, '[]', '[]',
                CASE WHEN $4::integer IS NULL THEN '2026-07-13'::timestamptz
                     ELSE '2026-11-01'::timestamptz END, now(), now())
    """, rows)


@pytest.mark.asyncio
async def test_upgrade_across_alert_type_commits_camera_retirement_only_with_reviews(scratch):
    assert await upgrade(scratch, "20261212_0026", "before-operational")
    client = await connection(scratch.name)
    run_id = uuid4()
    try:
        await insert_runs(client, [(run_id, "authorized_entry", "review_required", 1)])
        await client.execute("""
            INSERT INTO system_settings (key, category, value, is_secret)
            VALUES ('gemini_api_key', 'llm', '{"encrypted":"synthetic"}', true);
            ALTER TABLE anomalies ADD CONSTRAINT block_review_insert CHECK (false) NOT VALID
        """)
        assert not await upgrade(scratch, "head", "blocked-review")
        assert "block_review_insert" in (scratch.output / "blocked-review.log").read_text()
        assert await client.fetchval("SELECT version_num FROM alembic_version") == "20261212_0028"
        setting = "SELECT value->>'encrypted' FROM system_settings WHERE key='gemini_api_key'"
        assert await client.fetchval(setting) == "synthetic"
        await client.execute("ALTER TABLE anomalies DROP CONSTRAINT block_review_insert")
        assert await upgrade(scratch, "head", "retry-review")
        assert await client.fetchval(setting) is None
        assert await client.fetchval("SELECT id FROM anomalies") == Problem.NOTIFICATION.identity(run_id)
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider,enabled,expected", [
    ("local", True, False), ("openai", False, False), ("openai", True, True), ("gemini", True, False),
])
async def test_activity_upgrade_preserves_receipts_and_retires_manual_settings(scratch, provider, enabled, expected):
    assert await upgrade(scratch, "20261212_0028", "before")
    client = await connection(scratch.name)
    current = [uuid4() for _ in range(2)]
    legacy = [uuid4() for _ in range(54)]
    reviewed, old_chart, sent = uuid4(), uuid4(), uuid4()
    try:
        for key, value in (("llm_provider", provider), ("automatic_openai_analysis_enabled", enabled),
                           ("openai_api_key", "preserve"), ("gemini_api_key", "discard"),
                           ("anthropic_api_key", "discard"), ("ollama_base_url", "discard")):
            secret = key.endswith("_key")
            await client.execute("""
                INSERT INTO system_settings (key, category, value, is_secret) VALUES ($1, 'llm', $2, $3)
            """, key, json.dumps({"encrypted" if secret else "plain": value}), secret)
        await insert_runs(client, [
                (identity, "leaderboard_overtake" if identity == old_chart else "authorized_entry",
                 "provider_accepted" if identity == sent else "review_required", None if identity in legacy else 1)
                for identity in [*current, *legacy, reviewed, old_chart, sent]
            ])
        await client.execute("""
            INSERT INTO anomalies (id, anomaly_type, severity, message, resolved_at)
            VALUES ($1, 'OPERATIONAL', 'WARNING', 'Previously reviewed', now())
        """, Problem.NOTIFICATION.identity(reviewed))
        before = await client.fetch("SELECT * FROM notification_runs ORDER BY id")
    finally:
        await client.close()

    assert await upgrade(scratch, "20261212_0030", "after")
    client = await connection(scratch.name)
    try:
        assert await client.fetch("SELECT * FROM notification_runs ORDER BY id") == before
        assert await client.fetchval("SELECT count(*) FROM anomalies") == 3
        added = await client.fetch("SELECT id, context->>'origin_id' AS origin FROM anomalies WHERE resolved_at IS NULL")
        assert {row["id"]: row["origin"] for row in added} == {
            Problem.NOTIFICATION.identity(identity): str(identity) for identity in current
        }
        assert await client.fetchval("SELECT message FROM anomalies WHERE resolved_at IS NOT NULL") == "Previously reviewed"
        assert await client.fetchval("SELECT count(*) FROM system_settings") == 2
        assert await client.fetchval("""
            SELECT value->>'plain' FROM system_settings WHERE key = 'automatic_openai_analysis_enabled'
        """) == str(expected).lower()
        assert await client.fetchval("""
            SELECT value->>'encrypted' FROM system_settings WHERE key='openai_api_key'
        """) == "preserve"
        assert not await client.fetchval("SELECT EXISTS(SELECT FROM audit_logs WHERE metadata::text LIKE '%discard%')")
    finally:
        await client.close()
