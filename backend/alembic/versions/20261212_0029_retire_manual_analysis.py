"""Retire manual analysis, including the credentials used only for that feature."""

from alembic import op

revision = "20261212_0029"
down_revision = "20261212_0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # PostgreSQL must commit the enum added in 0027 before 0030 can use it.
    # Check it before deleting credentials so 0029 and 0030 still commit together.
    with op.get_context().autocommit_block():
        op.execute("SELECT 'OPERATIONAL'::anomalytype")

    # A previous Local override could mask an old opt-in. Removing that override
    # must never enable uploads. Keep only an explicitly active OpenAI selection.
    op.execute("""
        UPDATE system_settings SET
            description = 'Allow automatic OpenAI direction checks. Off keeps image analysis local.',
            value = jsonb_build_object('plain',
                (value->'plain' = 'true'::jsonb) IS TRUE
                AND EXISTS (SELECT FROM system_settings WHERE key='llm_provider' AND value->>'plain'='openai')
                AND EXISTS (SELECT FROM system_settings WHERE key='openai_api_key'
                    AND coalesce(nullif(value->>'encrypted', ''), nullif(btrim(value->>'plain'), '')) IS NOT NULL)),
            updated_at = now()
        WHERE key = 'automatic_openai_analysis_enabled'
    """)
    op.execute("""
        WITH retired AS (
            DELETE FROM system_settings WHERE key IN (
                'llm_provider', 'gemini_api_key', 'gemini_model', 'gemini_base_url',
                'anthropic_api_key', 'anthropic_model', 'anthropic_base_url',
                'ollama_base_url', 'ollama_model'
            ) RETURNING key
        )
        INSERT INTO audit_logs (id, category, action, actor, target_entity, target_id,
                                metadata, outcome, level)
        SELECT gen_random_uuid(), 'entity_management', 'system.feature_retirement',
               'schema_retirement', 'SystemSetting', 'manual_camera_analysis',
               jsonb_build_object('feature', 'manual_camera_analysis', 'removed_settings', count(*)),
               'success', 'info' FROM retired HAVING count(*) > 0
    """)


def downgrade() -> None:
    raise RuntimeError("Retired camera provider credentials cannot be restored by downgrade.")
