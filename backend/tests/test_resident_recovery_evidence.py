"""Synthetic GPS evidence contracts; no database, HTTP, camera or hardware I/O."""
import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services import resident_recovery_evidence as evidence
from app.services.resident_location_contracts import LocationRefresh

NOW = datetime(2026, 10, 2, 12, tzinfo=UTC)
PRIOR_ENTRY = NOW - timedelta(hours=1)


def sample(seconds_before, distance, accuracy=20):
    return {"at": (NOW - timedelta(seconds=seconds_before)).isoformat(),
            "distance_m": distance, "accuracy_m": accuracy}


def refreshed(samples, *, now=None, prior_entry_at=PRIOR_ENTRY):
    refresh = LocationRefresh(uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), "synthetic", NOW, NOW + timedelta(seconds=1),
                              NOW + timedelta(seconds=21), "binding", "epoch")
    return evidence.evaluate_refreshed_journey(samples, prior_entry_at=prior_entry_at,
        captured_at=NOW, now=now or NOW + timedelta(seconds=15), refresh=refresh)


def test_requested_post_capture_fix_completes_realistic_five_minute_updates():
    samples = [sample(740, 6762, 3), sample(440, 3550, 3), sample(140, 1197, 3), sample(-13, 7, 3)]
    assert evaluate(samples)[0] is False
    ready, reason, checks = refreshed(samples)
    assert ready and reason == "phone_return_corroborated"
    assert checks["requested_fix"] is True


def test_refreshed_away_cutoff_explains_the_denial():
    ready, reason, checks = refreshed([sample(705, 3500), sample(405, 1197), sample(-4, 7)])
    assert not ready and reason == "away_evidence_stale"
    assert (checks["last_away_age_s"], checks["last_away_limit_s"]) == (405, 300)


@pytest.mark.parametrize("samples,now", [
    ([sample(740, 6762), sample(440, 3550), sample(140, 1197)], NOW + timedelta(seconds=15)),
    ([sample(740, 6762), sample(440, 3550), sample(0, 7)], NOW + timedelta(seconds=15)),
    ([sample(740, 6762), sample(440, 3550), sample(-13, 7)], NOW + timedelta(seconds=15)),
    ([sample(440, 3550), sample(140, 1197), sample(-13, 140)], NOW + timedelta(seconds=15)),
    ([sample(440, 3550), sample(140, 1197), sample(-13, 7, 51)], NOW + timedelta(seconds=15)),
    ([sample(440, 3550), sample(140, 1197), sample(-13, 7)], NOW + timedelta(seconds=21)),
    ([sample(440, 3550), sample(140, 1197), sample(-16, 7)], NOW + timedelta(seconds=15)),
    ([sample(440, 3550), sample(140, 1197), sample(-4, 10), sample(-13, 7)], NOW + timedelta(seconds=15)),
    ([sample(440, 3550), sample(140, 1197), sample(-4, 2000), sample(-13, 7)], NOW + timedelta(seconds=15)),
])
def test_requested_location_never_authorizes_stale_inaccurate_replayed_or_late_fix(samples, now):
    assert refreshed(samples, now=now)[0] is False


def test_refresh_proof_is_bound_to_resident_read_configuration_and_connection():
    person_id = uuid.uuid4()
    vehicle_id = uuid.uuid4()
    refresh = LocationRefresh(uuid.uuid4(), person_id, vehicle_id, "synthetic", NOW, NOW, NOW + timedelta(seconds=20), "a", "b")
    facts = dict(person_id=person_id, vehicle_id=vehicle_id, source="synthetic", captured_at=NOW, binding="a", epoch="b", now=NOW)
    assert refresh.current(**facts)
    for key, value in [("person_id", uuid.uuid4()), ("vehicle_id", uuid.uuid4()), ("source", "other"),
                       ("captured_at", NOW + timedelta(seconds=1)),
                       ("binding", "changed"), ("epoch", "reconnected"), ("now", refresh.expires_at)]:
        assert not refresh.current(**{**facts, key: value})


def config(**overrides):
    values = {
        "missed_exit_recovery_enabled": True,
        "missed_exit_recovery_gate_latitude": 51.5,
        "missed_exit_recovery_gate_longitude": -0.1,
        "gate_admission_device_key": "synthetic-gate",
        "home_assistant_url": "https://synthetic.invalid",
        "home_assistant_token": "synthetic-transport-value",
        "apprise_urls": "",
    }
    return SimpleNamespace(**(values | overrides))


def return_samples():
    return [sample(420, 1500), sample(120, 700), sample(60, 350), sample(5, 100)]


def evaluate(samples, *, prior_entry_at=PRIOR_ENTRY, captured_at=NOW, now=NOW):
    return evidence.evaluate_journey(samples, prior_entry_at=prior_entry_at,
                                     captured_at=captured_at, now=now)


def state(*, latitude=51.501, longitude=-0.1, accuracy=20, at=NOW, source="gps"):
    return {"state": "not_home", "last_updated": at.isoformat(), "attributes": {
        "source_type": source, "latitude": latitude, "longitude": longitude,
        "gps_accuracy": accuracy,
    }}


def test_valid_return_requires_recent_away_and_approach_evidence():
    ready, reason, checks = evaluate(return_samples())
    assert ready is True
    assert reason == "phone_return_corroborated"
    assert checks["away_sample_count"] == 2
    assert checks["away_span_s"] == 300
    assert checks["approach_sample_count"] == 3
    assert checks["approach_span_s"] == 115
    assert checks["progress_beyond_uncertainty_m"] == 560
    assert checks["latest_age_at_capture_s"] == checks["latest_age_at_decision_s"] == 5
    assert checks["outward_leg"] is False
    assert checks["latest_distance_m"] == 100
    assert checks["latest_accuracy_m"] == 20


@pytest.mark.parametrize("samples, expected_reason", [
    ([], "prior_entry_or_samples_missing"),
    ([sample(420, 90), sample(120, 105), sample(60, 85), sample(5, 100)], "completed_arrival_episode"),
    ([sample(420, 515), sample(120, 505), sample(60, 350), sample(5, 100)], "away_not_established"),
    ([sample(400, 1500), sample(120, 700), sample(60, 350), sample(5, 100)], "away_not_established"),
    ([sample(420, 1500), sample(120, 700), sample(5, 100)], "approach_not_established"),
    ([sample(420, 1500), sample(120, 700), sample(60, 350), sample(30, 400), sample(5, 100)], "approach_not_established"),
    ([sample(420, 1500), sample(120, 700), sample(60, 350), sample(5, 140)], "outside_gate_proximity"),
])
def test_false_positive_trips_do_not_authorize_recovery(samples, expected_reason):
    ready, reason, _checks = evaluate(samples)
    assert ready is False
    assert reason == expected_reason


def test_short_approach_is_rejected_even_with_an_established_away_episode():
    samples = [sample(1000, 1500), sample(700, 700), sample(20, 600),
               sample(10, 350), sample(5, 100)]
    ready, reason, checks = evaluate(samples)
    assert ready is False
    assert reason == "approach_not_established"
    assert checks["approach_span_s"] == 15


def test_progress_inside_accuracy_uncertainty_is_rejected():
    samples = [sample(1000, 1500), sample(700, 700), sample(60, 300, 50),
               sample(30, 200, 50), sample(5, 100, 50)]
    ready, reason, checks = evaluate(samples)
    assert ready is False
    assert reason == "approach_not_established"
    assert checks["progress_beyond_uncertainty_m"] == 100


def test_old_excursion_cannot_be_reused_after_intervening_near_home_arrival():
    samples = [sample(2000, 1500), sample(1700, 700), sample(1600, 80),
               sample(120, 700), sample(60, 350), sample(5, 100)]
    ready, _reason, _checks = evaluate(samples)
    assert ready is False


@pytest.mark.parametrize("seconds_after_capture,expected", [
    (-300.000001, False), (-300, True), (0, True), (0.106924, True),
    (120, True), (120.000001, False),
])
def test_phone_fix_matches_either_side_of_plate_capture(seconds_after_capture, expected):
    latest = NOW - timedelta(seconds=5)
    capture = latest - timedelta(seconds=seconds_after_capture)
    decision = max(capture, latest) + timedelta(seconds=1)
    ready, reason, checks = evaluate(return_samples(), captured_at=capture, now=decision)
    assert ready is expected
    assert reason == ("phone_return_corroborated" if expected else "location_stale")
    assert checks["latest_age_at_capture_s"] == -seconds_after_capture
    assert checks["freshness_limit_s"] == 300
    assert checks["post_capture_limit_s"] == 120


def test_phone_fix_dated_after_the_decision_is_unusable():
    latest = NOW - timedelta(seconds=5)
    assert evaluate(return_samples(), captured_at=latest - timedelta(seconds=1),
                    now=latest - timedelta(microseconds=1))[:2] == (False, "location_stale")


def test_no_prior_entry_or_evidence_before_prior_entry_cannot_repair_an_exit():
    assert evaluate(return_samples(), prior_entry_at=None)[:2] == (
        False, "prior_entry_or_samples_missing")
    assert evaluate(return_samples(), prior_entry_at=NOW)[:2] == (
        False, "journey_before_prior_entry")


def test_only_post_entry_samples_count_towards_the_away_episode():
    ready, reason, checks = evaluate(return_samples(), prior_entry_at=NOW - timedelta(seconds=300))
    assert ready is False
    assert reason == "away_not_established"
    assert checks["away_sample_count"] == 1


@pytest.mark.parametrize("value", [True, False, float("nan"), float("inf"), "-inf", None, "invalid"])
def test_nonfinite_or_non_numeric_values_are_unusable(value):
    assert evidence.finite_number(value) is None


@pytest.mark.parametrize("latitude,longitude", [(91, 0), (-91, 0), (0, 181),
    (0, -181), (float("nan"), 0), (0, float("inf")), (True, 0), (0, None)])
def test_gate_coordinate_bounds_are_validated(latitude, longitude):
    assert evidence.gate_coordinates(config(missed_exit_recovery_gate_latitude=latitude,
        missed_exit_recovery_gate_longitude=longitude)) is None


def test_valid_coordinate_boundaries_and_distance_are_finite():
    assert evidence.gate_coordinates(config(missed_exit_recovery_gate_latitude=-90,
        missed_exit_recovery_gate_longitude=180)) == (-90, 180)
    assert evidence.distance_metres(0, 0.001, 0, 0) == pytest.approx(111.195, abs=0.5)


@pytest.mark.parametrize("accuracy", [0, -1, 50.01, True, float("nan"), float("inf"), None])
def test_accuracy_outside_explicit_bound_is_rejected(accuracy):
    result, reason = evidence.location_sample(state(accuracy=accuracy), state(latitude=51.502), config(), NOW)
    assert result is None
    assert reason == "accuracy_insufficient"


@pytest.mark.parametrize("latitude,longitude", [(91, 0), (0, 181),
    (float("nan"), 0), (0, float("inf")), (True, 0)])
def test_invalid_tracker_coordinates_are_rejected(latitude, longitude):
    result, reason = evidence.location_sample(state(latitude=latitude, longitude=longitude),
        state(latitude=51.502), config(), NOW)
    assert result is None
    assert reason == "invalid_coordinates"


@pytest.mark.parametrize("at", [NOW - timedelta(minutes=7, microseconds=1), NOW + timedelta(microseconds=1)])
def test_stale_or_future_tracker_timestamps_are_rejected(at):
    result, reason = evidence.location_sample(state(at=at), state(latitude=51.502), config(), NOW)
    assert result is None
    assert reason == "update_timestamp_invalid"


def test_fix_five_minutes_before_capture_can_reach_tracker_at_end_of_encounter():
    capture = NOW - timedelta(minutes=2)
    at = capture - timedelta(minutes=5)
    result, _ = evidence.location_sample(state(at=at), state(latitude=51.502, at=at - timedelta(minutes=1)),
                                         config(), NOW)
    assert result is not None and result["at"] == at.isoformat()
    assert evidence.location_matches_capture(at, capture, NOW)


def test_only_coordinate_changes_from_an_existing_gps_tracker_are_evidence():
    old = state(at=NOW - timedelta(minutes=1))
    for new, previous in [(state(accuracy=15), old), (state(), {}), (state(source="router"), old)]:
        result, reason = evidence.location_sample(new, previous, config(), NOW)
        assert result is None
        assert reason in {"coordinates_unchanged_or_bootstrap", "tracker_not_gps"}


def test_qualifying_update_stores_distance_accuracy_and_signature_without_raw_coordinates():
    result, reason = evidence.location_sample(state(accuracy=50), state(latitude=51.502), config(), NOW)
    assert reason == "qualifying_update"
    assert set(result) == {"at", "distance_m", "accuracy_m", "coordinate_hash"}
    assert result["accuracy_m"] == 50
    assert result["distance_m"] == pytest.approx(111.195, abs=0.5)
    assert len(result["coordinate_hash"]) == 64


def test_opposite_side_teleport_is_rejected_even_at_same_gate_radius():
    old = state(latitude=51.49, at=NOW - timedelta(seconds=1))
    new = state(latitude=51.51)
    assert evidence.distance_metres(51.49, -0.1, 51.5, -0.1) == pytest.approx(
        evidence.distance_metres(51.51, -0.1, 51.5, -0.1), abs=0.01)
    result, reason = evidence.location_sample(new, old, config(), NOW)
    assert result is None
    assert reason == "implausible_location_jump"


@pytest.mark.parametrize("value", [None, "not-a-time", "2026-10-02T12:00:00"])
def test_naive_or_invalid_times_are_rejected(value):
    assert evidence.parse_time(value) is None


def test_explicit_timezone_times_are_normalized_to_utc():
    assert evidence.parse_time("2026-10-02T13:00:00+01:00") == NOW
    assert evidence.parse_time("2026-10-02T12:00:00Z") == NOW


@pytest.mark.parametrize("owner_field,config_field", [
    ("is_active", None), ("missed_exit_recovery_enabled", None),
    ("missed_exit_recovery_tracker_entity_id", None),
    ("home_assistant_mobile_app_notify_service", None),
    (None, "missed_exit_recovery_enabled"), (None, "missed_exit_recovery_gate_latitude"),
    (None, "gate_admission_device_key"), (None, "home_assistant_url"),
    (None, "home_assistant_token"), (None, "apprise_urls"),
])
def test_configuration_fingerprint_revokes_authority_after_owner_or_transport_change(monkeypatch, owner_field, config_field):
    from app.services import notification_requests
    monkeypatch.setattr(notification_requests, "confirmation_token_hash",
        lambda value: hashlib.sha256(value.encode()).hexdigest())
    person = SimpleNamespace(id="synthetic-owner", is_active=True,
        missed_exit_recovery_enabled=True, missed_exit_recovery_tracker_entity_id="device_tracker.synthetic",
        home_assistant_mobile_app_notify_service="notify.mobile_app_synthetic")
    runtime = config()
    original = evidence.configuration_binding(person, runtime)
    assert len(original) == 64
    if owner_field:
        value = getattr(person, owner_field)
        setattr(person, owner_field, not value if isinstance(value, bool) else value + "_changed")
    else:
        value = getattr(runtime, config_field)
        setattr(runtime, config_field, not value if isinstance(value, bool) else
                value + 0.01 if isinstance(value, float) else value + "_changed")
    assert evidence.configuration_binding(person, runtime) != original
