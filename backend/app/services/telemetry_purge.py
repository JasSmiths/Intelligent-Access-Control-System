"""Commit the database purge and its evidence before touching files."""

import asyncio
import os
import stat
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.task_lifecycle import drain_owned
from app.models import ActionConfirmation, AuditLog, TelemetrySpan, TelemetryTrace, User
from app.services.mutation_context import load_active_admin
from app.services.telemetry import (
    TELEMETRY_CATEGORY_CRUD,
    actor_from_user,
    telemetry,
    write_audit_log,
)


def clear_files(root: Path, *, truncate: bool) -> tuple[int, int, int]:
    """Count only successful operations. Never follow links or empty a shared inode."""
    cleared = size = failed = 0

    def unreadable(_: OSError) -> None:
        nonlocal failed
        failed += 1

    try:
        if root.is_symlink():
            return 0, 0, 1
        for _, directories, files, parent in os.fwalk(root, onerror=unreadable):
            for name in files + directories:
                try:
                    entry = os.stat(name, dir_fd=parent, follow_symlinks=False)
                    if stat.S_ISDIR(entry.st_mode):
                        continue
                    if not stat.S_ISREG(entry.st_mode) or entry.st_nlink != 1:
                        failed += 1
                        continue
                    if truncate:
                        descriptor = os.open(name, os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
                        try:
                            current = os.fstat(descriptor)
                            if not os.path.samestat(entry, current) or current.st_nlink != 1:
                                failed += 1
                                continue
                            os.ftruncate(descriptor, 0)
                        finally:
                            os.close(descriptor)
                    else:
                        os.unlink(name, dir_fd=parent)
                    cleared += 1
                    size += entry.st_size
                except OSError:
                    failed += 1
    except FileNotFoundError:
        pass  # No artifact directory before the first capture.
    except OSError:
        failed += 1
    return cleared, size, failed


async def purge_telemetry_records(
    session: AsyncSession, *, user: User, confirmation: ActionConfirmation, scope: str,
) -> dict[str, Any]:
    if scope not in {"telemetry", "full"}:
        raise ValueError("Unknown telemetry purge scope.")
    await telemetry.flush()
    actor = await load_active_admin(session, user.id, auth_version=user.auth_session_version, lock=True)
    include_logs = scope == "full"
    tables = "telemetry_spans, telemetry_traces" + (", audit_logs" if include_logs else "")
    await session.execute(text(f"LOCK TABLE {tables} IN ACCESS EXCLUSIVE MODE"))
    deleted: dict[str, int] = {}
    for key, model in (("traces", TelemetryTrace), ("spans", TelemetrySpan), ("audit_logs", AuditLog)):
        deleted[key] = int(await session.scalar(select(func.count()).select_from(model)) or 0)
    deleted["audit_logs_preserved"] = 0 if include_logs else deleted["audit_logs"]
    if not include_logs:
        deleted["audit_logs"] = 0
    await session.execute(text(f"TRUNCATE TABLE {tables} RESTART IDENTITY"))
    receipt = str(confirmation.id)
    label = actor_from_user(actor)
    await write_audit_log(
        session, category=TELEMETRY_CATEGORY_CRUD, action="telemetry.purge.database",
        actor=label, actor_user_id=actor.id, target_entity="Telemetry", target_id=receipt,
        metadata={"scope": scope, "deleted": deleted, "confirmation_id": receipt, "files": "pending"},
    )
    confirmation.outcome = "files_pending"
    await session.commit()

    async def finish() -> dict[str, Any]:
        artifacts = settings.data_dir / "telemetry-artifacts"
        files, _, artifact_failures = await asyncio.to_thread(clear_files, artifacts, truncate=False)
        logs = size = log_failures = 0
        if include_logs:
            workspace = settings.workspace_dir / "logs"
            logs, size, log_failures = await asyncio.to_thread(
                clear_files, workspace if workspace.exists() else settings.log_dir, truncate=True
            )
        deleted.update(artifact_files=files, log_files=logs, log_file_bytes=size)
        failures = {"artifact_files": artifact_failures, "log_files": log_failures}
        partial = any(failures.values())
        outcome = "partial" if partial else "purged"
        result = {"status": outcome, "scope": scope, "deleted": deleted, "failed": failures,
                  "confirmation_id": receipt}
        confirmation.outcome = outcome
        await write_audit_log(
            session, category=TELEMETRY_CATEGORY_CRUD, action="telemetry.purge", actor=label,
            actor_user_id=actor.id, target_entity="Telemetry", target_id=receipt, metadata=result,
            outcome="partial" if partial else "success", level="warning" if partial else "info",
        )
        await session.commit()
        return result

    return await drain_owned(finish())
