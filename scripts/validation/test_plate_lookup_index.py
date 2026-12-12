"""Repeated plate lookups must retain the index on disposable synthetic data."""

from test_recovery_boundaries import isolated_resources as isolated_resources

import json
import time
import tracemalloc
import uuid

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.dialects.postgresql.asyncpg import dialect

from scripts.benchmarks.evidence import write_evidence

from app.db.session import AsyncSessionLocal
from app.models import Vehicle
from app.services import access_events
from app.services.access.completion_database import access_session
from app.services.access.plate_matching import exact_plate_match, match_candidates, normalized_vehicle_plate


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [16, 2000])
async def test_actual_plate_query_uses_index_with_generic_prepared_plan(monkeypatch, tmp_path, size):
    captured = []
    scope_closes = []
    async with AsyncSessionLocal() as session:
        await session.execute(insert(Vehicle), [
            {"id": uuid.uuid4(), "registration_number": "ab-10 cde" if i == size // 2 else f"PL{i:06d}",
             "is_active": i % 10 != 0 or i == size // 2}
            for i in range(size)
        ])
        await session.execute(text("ANALYZE vehicles"))

        class QuerySession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                pass

            async def close(self):
                # This query spy borrows the enclosing fixture transaction.
                # Its actual connection remains owned by the outer session.
                scope_closes.append(True)

            async def scalars(self, statement):
                captured.append(statement)
                return await session.scalars(statement)

        monkeypatch.setattr(access_events, "AsyncSessionLocal", QuerySession)
        service = access_events.AccessEventService()
        full = ("AB10CDE",)
        match = await service._known_vehicle_match(full, 0.78)
        assert match["registration_number"] == "ab-10 cde" and match["exact"]
        assert len(captured) == 1 and scope_closes == [True]
        compiled = captured[0].compile(dialect=dialect(), compile_kwargs={"render_postcompile": True})
        assert [compiled.params[key] for key in compiled.positiontup] == [2, "AB10CDE"]

        async def previous_exact():
            # The pre-extraction worker query, including its session lifetime.
            async with access_session(QuerySession) as db:
                rows = (await db.scalars(select(Vehicle.registration_number)
                                        .where(normalized_vehicle_plate().in_(full)).limit(2))).all()
                return match_candidates(full, rows, 0.78)

        async def confirmation_probe():
            # Only the incremental lookup after the partial has been corroborated.
            async with access_session(QuerySession) as db:
                return await exact_plate_match(db, full, 0.78)

        samples = {}
        for label, probe in (
            ("before_exact", previous_exact),
            ("after_exact", lambda: service._known_vehicle_match(full, 0.78)),
            ("extra_confirmed_lookup", confirmation_probe),
        ):
            assert await probe() == match
            timings, peaks = [], []
            for _ in range(3):
                captured.clear()
                scope_closes.clear()
                tracemalloc.start()
                try:
                    start = time.perf_counter()
                    result = await probe()
                    timings.append((time.perf_counter() - start) * 1000)
                    peaks.append(tracemalloc.get_traced_memory()[1])
                finally:
                    tracemalloc.stop()
                assert result == match
                assert len(captured) == 1 and scope_closes == [True]
                # The same parameterized query and bindings share the EXPLAIN below.
                observed = captured[0].compile(dialect=dialect(), compile_kwargs={"render_postcompile": True})
                assert str(observed) == str(compiled) and observed.params == compiled.params
            samples[label] = {"query_count": len(captured), "timings_ms": timings,
                              "peak_python_bytes": peaks, "payload_bytes": len(json.dumps(result).encode())}

        await session.execute(text("SET LOCAL plan_cache_mode = force_generic_plan"))
        # SQL comes from the actual SQLAlchemy query. Only this synthetic candidate
        # is supplied to EXECUTE; no installation data or dynamic SQL identifiers.
        await session.execute(text(f"PREPARE iacs_plate_lookup (integer, varchar) AS {compiled}"))
        try:
            result = await session.execute(text(
                "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) EXECUTE iacs_plate_lookup(2, 'AB10CDE')"
            ))
            complete_plan = result.scalar_one()
            plan = complete_plan[0]["Plan"]
            write_evidence(tmp_path / "plate-generic-plan.json", {
                "dataset": {"vehicles": size}, "query_count": 1, "query": str(compiled),
                "plan_cache_mode": "force_generic_plan", "query_plan": complete_plan,
                "lookups": samples, "returned_rows": plan["Actual Rows"],
            })

            def index_names(node):
                return [node.get("Index Name"), *(name for child in node.get("Plans", []) for name in index_names(child))]

            if size == 2000:  # A sequential scan may be cheaper for the small fixture.
                assert "ix_vehicles_normalized_plate" in index_names(plan), plan
            assert plan["Actual Rows"] == 1
        finally:
            await session.execute(text("DEALLOCATE iacs_plate_lookup"))
            await session.rollback()
