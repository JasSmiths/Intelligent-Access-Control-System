"""Single checked-body/strict target policy; pure host-side source inspection.

Package owners include future modules automatically. Finite legacy overrides in
mixed packages preserve the existing checked scope; they are migration debt, not
permission to exempt new owners. Strict targets also enter checked-body checks.
"""

from dataclasses import dataclass
from pathlib import PurePosixPath


@dataclass(frozen=True)
class TypeOwner:
    path: str
    level: str
    exceptions: tuple[tuple[str, str], ...] = ()


# These established boundaries cannot silently become unclassified if a package
# registration is removed. New cohesive owners belong here and in TYPE_OWNERS.
PROTECTED_PACKAGES = (
    'app/services/directory', 'app/services/access',
    'app/services/workflows', 'app/modules/dvsa', 'app/modules/unifi_protect',
)
TYPE_OWNERS = (
    TypeOwner('app/modules/lpr/base.py', 'strict'),
    TypeOwner('app/services/resident_location_contracts.py', 'strict'),
    TypeOwner('app/services/resident_location_refresh.py', 'strict'),
    TypeOwner('app/services/resident_phone_arrivals.py', 'strict'),
    TypeOwner('app/services/search.py', 'strict'),
    TypeOwner('app/services/alert_reads.py', 'strict'),
    TypeOwner('app/services/attention.py', 'strict'),
    TypeOwner('app/services/integration_attention.py', 'strict'),
    TypeOwner('app/services/durable_work.py', 'strict'),
    TypeOwner('app/services/durable_readiness.py', 'strict'),
    TypeOwner('app/services/visitor_lifecycle.py', 'strict'),
    TypeOwner('app/services/movement_work.py', 'strict'),
    TypeOwner('app/services/movement/review.py', 'strict'),
    TypeOwner('app/models/visitor_timing.py', 'strict'),
    TypeOwner('app/services/auth.py', 'checked'),
    TypeOwner('app/services/historical_discovery.py', 'strict'),
    TypeOwner('app/services/user_accounts.py', 'strict'),
    TypeOwner('app/api/v1/users.py', 'checked'),
    TypeOwner('app/api/v1/auth.py', 'checked'),
    TypeOwner('app/services/settings.py', 'checked'),
    TypeOwner('app/services/profile_photos.py', 'checked'),
    TypeOwner('app/services/movement_fsm.py', 'strict'),
    TypeOwner('app/services/settings_validation.py', 'strict'),
    TypeOwner('app/services/settings_activation.py', 'strict'),
    TypeOwner('app/services/integration_testing.py', 'strict'),
    TypeOwner('app/services/integration_settings.py', 'strict'),
    TypeOwner('app/modules/notifications/apprise_urls.py', 'strict'),
    TypeOwner('app/services/action_confirmations.py', 'strict'),
    TypeOwner('app/services/auth_root.py', 'strict'),
    TypeOwner('app/services/automation_policy.py', 'strict'),
    TypeOwner('app/services/automation_execution.py', 'strict'),
    TypeOwner('tools/report_pdf_smoke.py', 'strict'),
    TypeOwner('app/models/access_pipeline.py', 'strict'),
    TypeOwner('app/modules/access_devices/binding_policies.py', 'strict'),
    TypeOwner('app/services/notification_runs.py', 'checked'),
    TypeOwner('app/services/notification_dispatch.py', 'strict'),
    TypeOwner('app/services/notification_rules.py', 'checked'),
    TypeOwner('app/services/notification_recipient_binding.py', 'strict'),
    TypeOwner('app/services/mutation_context.py', 'checked'),
    TypeOwner('app/services/schedule_assignments.py', 'checked'),
    TypeOwner('app/services/schedule_operations.py', 'checked'),
    TypeOwner('app/services/schedule_dependency_reads.py', 'strict'),
    TypeOwner('app/services/domain_events.py', 'checked'),
    TypeOwner('app/services/telemetry.py', 'checked'),
    TypeOwner('app/services/telemetry_purge.py', 'strict'),
    TypeOwner('app/services/event_bus.py', 'strict'),
    TypeOwner('app/services/realtime_contracts.py', 'strict'),
    TypeOwner('app/services/realtime_connections.py', 'strict'),
    TypeOwner('app/api/v1/realtime.py', 'checked'),
    TypeOwner('app/modules/home_assistant/input_boolean_contracts.py', 'strict'),
    TypeOwner('app/modules/home_assistant/input_booleans.py', 'strict'),
    TypeOwner('app/services/ha_presence_contracts.py', 'strict'),
    TypeOwner('app/services/ha_presence_database.py', 'strict'),
    TypeOwner('app/services/home_assistant_configuration.py', 'strict'),
    TypeOwner('app/services/ha_presence_policy.py', 'strict'),
    TypeOwner('app/services/ha_presence_reservations.py', 'strict'),
    TypeOwner('app/services/ha_presence_attempts.py', 'strict'),
    TypeOwner('app/services/ha_presence_worker.py', 'strict'),
    TypeOwner('app/services/ha_presence_resolution_contracts.py', 'strict'),
    TypeOwner('app/services/ha_presence_resolutions.py', 'strict'),
    TypeOwner('app/services/access_events.py', 'checked'),
    TypeOwner('app/api/v1/events.py', 'strict'),
    TypeOwner('app/api/v1/access.py', 'strict'),
    TypeOwner('app/api/v1/history.py', 'strict'),
    TypeOwner('app/api/v1/notifications.py', 'strict'),
    TypeOwner('test_support/access_scenarios.py', 'checked'),
    TypeOwner('test_support/users.py', 'checked'),
    TypeOwner('app/services/lpr_ingest.py', 'strict'),
    TypeOwner('app/services/unifi_protect_contracts.py', 'strict'),
    TypeOwner('app/services/unifi_protect_operations.py', 'strict'),
    TypeOwner('app/services/unifi_protect_runtime.py', 'strict'),
    TypeOwner('app/services/unifi_protect.py', 'checked'),
    TypeOwner('app/services/lpr_timing.py', 'checked'),
    TypeOwner('app/services/vehicle_visual_detections.py', 'checked'),
    TypeOwner('app/modules/unifi_protect', 'strict', (('client.py', 'checked'),)),
    TypeOwner('app/ai/providers.py', 'strict'),
    TypeOwner('app/services/notification_rendering.py', 'checked'),
    TypeOwner('app/services/vehicle_information.py', 'strict'),
    TypeOwner('app/services/vehicle_information_contracts.py', 'strict'),
    TypeOwner('app/services/vehicle_information_store.py', 'strict'),
    TypeOwner('app/services/vehicle_information_jobs.py', 'strict'),
    TypeOwner('app/services/vehicle_information_authorization.py', 'strict'),
    TypeOwner('app/composition.py', 'strict'),
    TypeOwner('app/services/integration_effects.py', 'strict'),
    TypeOwner('app/services/gate_controller.py', 'strict'),
    TypeOwner('app/services/access_device_outcomes.py', 'strict'),
    TypeOwner('app/services/gate_malfunction_policy.py', 'strict'),
    TypeOwner('app/schemas/directory.py', 'strict'),
    TypeOwner('app/services/reports.py', 'checked'),
    TypeOwner('app/services/report_durations.py', 'strict'),
    TypeOwner('app/services/report_contracts.py', 'strict'),
    TypeOwner('app/services/report_reads.py', 'strict'),
    TypeOwner('app/services/historical_candidates.py', 'strict'),
    TypeOwner('app/services/restart_backfill.py', 'checked'),
    TypeOwner('app/services/presence_reads.py', 'strict'),
    TypeOwner('app/services/expected_presence.py', 'strict'),
    TypeOwner('app/services/report_images.py', 'strict'),
    TypeOwner('app/services/report_renderer.py', 'strict'),
    TypeOwner('app/services/report_exports.py', 'strict'),
    TypeOwner('app/services/notifications.py', 'strict'),
    TypeOwner('app/services/notification_planning.py', 'strict'),
    TypeOwner('app/services/notification_authorization.py', 'strict'),
    TypeOwner('app/services/notification_recipients.py', 'strict'),
    TypeOwner('app/services/automations.py', 'strict'),
    TypeOwner('app/services/automation_actions.py', 'strict'),
    TypeOwner('app/services/automation_rules.py', 'strict'),
    TypeOwner('app/services/automation_webhooks.py', 'strict'),
    TypeOwner('app/services/automation_time_intake.py', 'strict'),
    TypeOwner('app/services/automation_serialization.py', 'strict'),
    TypeOwner('app/services/workflow_dispatch_ports.py', 'strict'),
    TypeOwner('app/services/workflow_session.py', 'strict'),
    TypeOwner('app/services/automation_dispatch.py', 'strict'),
    TypeOwner('app/services/automation_scheduling.py', 'strict'),
    TypeOwner('app/services/lpr_zone_shadow.py', 'strict'),
    TypeOwner('app/services/directory', 'strict'),
    TypeOwner('app/services/access', 'strict', (
        ('authorization.py', 'checked'),
        ('evidence.py', 'checked'),
        ('execution.py', 'checked'),
        ('hardware.py', 'checked'),
        ('payloads.py', 'checked'),
        ('reads.py', 'checked'),
        ('__init__.py', 'legacy'),
        ('delivery.py', 'legacy'),
        ('historical.py', 'legacy'),
        ('snapshots.py', 'legacy'),
    )),
    TypeOwner('app/services/workflows', 'strict', (
        ('__init__.py', 'legacy'),
        ('automation_definition.py', 'legacy'),
        ('catalog.py', 'legacy'),
        ('context.py', 'legacy'),
        ('notification_payloads.py', 'legacy'),
        ('template_recipients.py', 'legacy'),
        ('vehicle_away.py', 'legacy'),
        ('visitor_notifications.py', 'legacy'),
    )),
    TypeOwner('app/modules/dvsa', 'strict', (
        ('__init__.py', 'legacy'),
    )),
)


def _safe_path(relative):
    path = PurePosixPath(relative)
    return bool(relative) and not path.is_absolute() and '..' not in path.parts


def classified_modules(root, owners=TYPE_OWNERS):
    """Return module levels, including explicit legacy debt, and policy errors."""
    backend = root / 'backend'
    classified = {}
    errors = []
    seen = set()
    for owner in owners:
        if not _safe_path(owner.path) or owner.path in seen:
            errors.append('Invalid or duplicate type owner: ' + owner.path)
            continue
        seen.add(owner.path)
        if owner.level not in {'checked', 'strict'}:
            errors.append('Unknown type owner level: ' + owner.path)
            continue
        path = backend / owner.path
        if not path.exists() or path.is_symlink() or not path.resolve().is_relative_to(backend.resolve()):
            errors.append('Missing or unsafe type owner: ' + owner.path)
            continue
        exceptions = dict(owner.exceptions)
        if len(exceptions) != len(owner.exceptions):
            errors.append('Duplicate type override: ' + owner.path)
        if owner.exceptions and not path.is_dir():
            errors.append('Type overrides require a package: ' + owner.path)
        files = sorted(path.rglob('*.py')) if path.is_dir() else [path]
        members = {file.relative_to(path).as_posix() for file in files} if path.is_dir() else set()
        for relative, level in owner.exceptions:
            if not _safe_path(relative) or relative not in members or level not in {'checked', 'strict', 'legacy'}:
                errors.append('Unknown or orphan type override: ' + owner.path + '/' + relative)
            elif level == owner.level:
                errors.append('Redundant type override: ' + owner.path + '/' + relative)
        for file in files:
            relative = file.relative_to(backend).as_posix()
            level = exceptions.get(file.relative_to(path).as_posix(), owner.level) if path.is_dir() else owner.level
            if file.suffix != '.py' or file.is_symlink():
                errors.append('Unsafe type module: ' + relative)
            if relative in classified:
                errors.append('Overlapping type owners: ' + relative)
            classified[relative] = level
    for package in PROTECTED_PACKAGES:
        path = backend / package
        if not path.is_dir():
            errors.append('Missing protected type package: ' + package)
        for file in sorted(path.rglob('*.py')):
            relative = file.relative_to(backend).as_posix()
            if relative not in classified:
                errors.append('Unclassified protected type module: ' + relative)
    return classified, errors


def type_targets(root, level, owners=TYPE_OWNERS):
    if level not in {'checked', 'strict'}:
        raise ValueError('Unknown type check level: ' + level)
    classified, errors = classified_modules(root, owners)
    if errors:
        raise ValueError('; '.join(errors))
    selected = {'strict'} if level == 'strict' else {'checked', 'strict'}
    targets = []
    for owner in owners:
        path = root / 'backend' / owner.path
        # Use a package argument wherever its coverage is uniform. Mixed existing
        # packages expand to filenames so their finite legacy exceptions remain
        # exact, while newly added files inherit their owner's declared default.
        if not owner.exceptions and owner.level in selected:
            targets.append(owner.path)
        elif path.is_dir():
            targets.extend(relative for relative, mode in sorted(classified.items())
                           if relative.startswith(owner.path + '/') and mode in selected)
    return targets


def type_commands(root, owners=TYPE_OWNERS):
    return {
        'mypy': ['-m', 'mypy', '--cache-dir=/tmp/mypy', '--check-untyped-defs',
                 *type_targets(root, 'checked', owners)],
        'typed-contracts': ['-m', 'mypy', '--cache-dir=/tmp/mypy-contracts',
                            '--check-untyped-defs', '--disallow-untyped-defs',
                            *type_targets(root, 'strict', owners)],
    }
