"""Host-safe checks of required suites and command construction; no IACS or Docker.

All runner process/container checks are replaced before execute() is called.
Only temporary files, advisory locks and repository source text are inspected.
"""

from contextlib import ExitStack
import io
import json
import shutil
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import recovery_checks
from runtime_pdf_smoke import image_identity as pdf_image_identity, smoke_command
from type_targets import TYPE_OWNERS, TypeOwner, classified_modules, type_commands, type_targets
from validate import ValidationRunBusyError, Harness, arguments, validation_run_lock, image_references, run


ROOT = Path(__file__).resolve().parents[2]


class RuntimePdfSmokeTests(unittest.TestCase):
    def test_successful_pdf_with_failed_cleanup_is_not_success(self):
        from unittest.mock import Mock
        from runtime_pdf_smoke import run_smoke
        with tempfile.TemporaryDirectory() as temporary:
            evidence=Path(temporary).resolve()
            inspection=Mock();inspection.production_state.return_value={'containers':[]}
            inspection.owned=[];inspection.results={'cleanup':1,'cleanup_evidence':1}
            def check(name,*args,**kwargs):
                if name=='smoke':(inspection.run/'artifacts/report.pdf').write_bytes(b'%PDF-synthetic')
                return 0
            inspection.check.side_effect=check
            with patch('runtime_pdf_smoke.Harness',return_value=inspection),patch('runtime_pdf_smoke.StorageGuard'),patch('runtime_pdf_smoke.discover_sources',return_value=([],{})),patch('runtime_pdf_smoke.copy_sources',return_value={}),patch('runtime_pdf_smoke.image_identity',return_value={'id':'sha256:synthetic','size_bytes':1,'user':'iacs'}),patch('sys.stdout'):
                self.assertEqual(run_smoke(['--image','inert','--evidence-root',str(evidence)]),1)
            receipt=json.loads((inspection.run/'result.json').read_text())
            self.assertEqual(receipt['status'],'failed')
            self.assertEqual(receipt['cleanup_results'],{'cleanup':1,'cleanup_evidence':1})

    def test_smoke_uses_installed_runtime_without_network_or_code_overlays(self):
        command = smoke_command('sha256:synthetic', Path('/owned/results'), 'owned-smoke')
        self.assertEqual(command[command.index('--network') + 1], 'none')
        self.assertEqual(command[command.index('--mount') + 1], 'type=bind,src=/owned/results,dst=/results')
        self.assertEqual(command.count('--mount'), 1)
        self.assertNotIn('--user', command)
        self.assertNotIn('PYTHONPATH', ' '.join(command))
        self.assertNotIn('/deps', ' '.join(command))
        self.assertIn('tools.report_pdf_smoke', command)
        self.assertIn('--read-only', command)

    def test_image_must_supply_its_own_non_root_runtime_user(self):
        for user in ('', '0', 'root', '0:1000', 'root:1000'):
            row = [{'Id': 'sha256:synthetic', 'Size': 1, 'Config': {'User': user}}]
            with self.subTest(user=user), patch('runtime_pdf_smoke.subprocess.check_output', return_value=json.dumps(row)), self.assertRaises(ValueError):
                pdf_image_identity('synthetic')
        row = [{'Id': 'sha256:synthetic', 'Size': 1, 'Config': {'User': 'iacs'}}]
        with patch('runtime_pdf_smoke.subprocess.check_output', return_value=json.dumps(row)):
            self.assertEqual(pdf_image_identity('synthetic')['user'], 'iacs')


class OwnedContainerCleanupTests(unittest.TestCase):
    def test_owned_cleanup_removes_only_its_labeled_container_and_anonymous_volumes(self):
        from types import SimpleNamespace
        harness = Harness.__new__(Harness)
        harness.prefix = 'iacs-validation-fixture'
        harness.owned = ['owned', 'unrelated']
        harness.results = {}
        harness.capture = lambda *args: ''
        receipts = {}
        harness.write = lambda name, value: receipts.update({name: value})
        removed = []
        def command(arguments, **kwargs):
            if arguments[:2] == ['docker', 'inspect']:
                label = harness.prefix if arguments[-1] == 'owned' else 'another-validation-run'
                return SimpleNamespace(returncode=0, stdout=json.dumps([{'Config': {'Labels': {'iacs.validation': label}}}]))
            self.assertEqual(arguments, ['docker', 'rm', '-f', '-v', 'owned'])
            removed.append(arguments[-1])
            return SimpleNamespace(returncode=0)
        with patch('validate.subprocess.run', command):
            harness.cleanup()
        self.assertEqual(removed, ['owned'])
        self.assertEqual(receipts['cleanup.json'], {'failures': ['unrelated'], 'remaining': ''})
        self.assertEqual(harness.results['cleanup'], 1)


class TypeCoverageTests(unittest.TestCase):
    def test_preserves_baseline_coverage_and_flags_with_strict_as_checked_subset(self):
        baseline = json.loads((ROOT / 'scripts/validation/type_coverage_baseline.json').read_text())

        def expanded(targets, root=ROOT):
            selected = set()
            for relative in targets:
                path = root / 'backend' / relative
                if path.is_dir():
                    selected.update(file.relative_to(root / 'backend').as_posix() for file in path.rglob('*.py'))
                else:
                    selected.add(relative)
            return selected

        commands = type_commands(ROOT)
        self.assertEqual(commands['mypy'][:4], ['-m', 'mypy', '--cache-dir=/tmp/mypy', '--check-untyped-defs'])
        self.assertEqual(commands['typed-contracts'][:5], ['-m', 'mypy', '--cache-dir=/tmp/mypy-contracts', '--check-untyped-defs', '--disallow-untyped-defs'])
        checked, strict = expanded(type_targets(ROOT, 'checked')), expanded(type_targets(ROOT, 'strict'))
        self.assertLessEqual(expanded(baseline['checked']), checked)
        self.assertLessEqual(expanded(baseline['strict']), strict)
        self.assertLessEqual(strict, checked)
        # The finite legacy list may shrink as owners migrate; never grow it to
        # exclude newly extracted code from a protected package.
        classified, errors = classified_modules(ROOT)
        self.assertEqual(errors, [])
        self.assertLessEqual({path for path, mode in classified.items() if mode == 'legacy'}, set(baseline['legacy']))

    def test_new_package_modules_automatically_enter_both_derived_commands(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for relative in classified_modules(ROOT)[0]:
                destination = root / 'backend' / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(ROOT / 'backend' / relative, destination)
            for package in ('directory', 'workflows', 'access'):
                module = f'app/services/{package}/new_owner.py'
                (root / 'backend' / module).write_text('def example() -> int: return 1\n')
                classified, errors = classified_modules(root)
                self.assertEqual(errors, [])
                self.assertEqual(classified[module], 'strict')
                for level in ('checked', 'strict'):
                    targets = type_targets(root, level)
                    self.assertTrue(module in targets or f'app/services/{package}' in targets)

    def test_removing_a_protected_package_fails_closed(self):
        owners = tuple(owner for owner in TYPE_OWNERS if owner.path != 'app/services/directory')
        self.assertTrue(any('Unclassified protected type module' in error for error in classified_modules(ROOT, owners)[1]))
        with self.assertRaisesRegex(ValueError, 'Unclassified protected type module'):
            type_commands(ROOT, owners)

    def test_invalid_duplicate_overlapping_and_orphan_declarations_fail(self):
        directory = TypeOwner('app/services/directory', 'strict')
        cases = (
            (*TYPE_OWNERS, directory),
            (*TYPE_OWNERS, TypeOwner('app/services/directory/reads.py', 'checked')),
            (*TYPE_OWNERS, TypeOwner('../escape.py', 'strict')),
            (*TYPE_OWNERS, TypeOwner('app/missing.py', 'strict')),
            (*TYPE_OWNERS, TypeOwner('app/composition.py', 'unknown')),
            tuple(TypeOwner(owner.path, owner.level, (('missing.py', 'legacy'),)) if owner == directory else owner for owner in TYPE_OWNERS),
            tuple(TypeOwner(owner.path, owner.level, (('reads.py', 'unknown'),)) if owner == directory else owner for owner in TYPE_OWNERS),
            tuple(TypeOwner(owner.path, owner.level, (('reads.py', 'legacy'), ('reads.py', 'legacy'))) if owner == directory else owner for owner in TYPE_OWNERS),
        )
        for owners in cases:
            with self.subTest(owners=owners), self.assertRaises(ValueError):
                type_commands(ROOT, owners)

    def test_only_explicit_database_suffixes_auto_register(self):
        with tempfile.TemporaryDirectory() as directory:
            for name in ('test_new_persistence.py', 'test_new_upgrade.py', 'test_unknown.py'):
                (Path(directory) / name).touch()
            self.assertEqual(recovery_checks.database_suites(Path(directory)), [
                'scripts/validation/test_new_persistence.py', 'scripts/validation/test_new_upgrade.py'])

    def test_unclassified_suite_and_missing_helpers_are_rejected(self):
        omitted = recovery_checks.PERSISTENCE_TESTS[0]
        with patch.object(recovery_checks, 'PERSISTENCE_TESTS', recovery_checks.PERSISTENCE_TESTS[1:]):
            self.assertIn('Unclassified validation test: ' + omitted, recovery_checks.inventory_errors(ROOT))
        with patch.object(recovery_checks, 'REQUIRED_HELPERS', [*recovery_checks.REQUIRED_HELPERS, 'scripts/validation/missing_helper.py']):
            self.assertIn('Missing required helper: scripts/validation/missing_helper.py', recovery_checks.inventory_errors(ROOT))


class RecoveryProfileTests(unittest.TestCase):
    def test_restore_rehearsal_requires_explicit_full_mode_selection(self):
        self.assertFalse(arguments(['--mode', 'full', '--allow-downloads']).database_restore)
        requested = arguments(['--mode', 'full', '--allow-downloads', '--database-restore'])
        self.assertTrue(requested.database_restore)
        for mode in ('snapshot', 'db-free'):
            with self.subTest(mode=mode), patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit):
                arguments(['--mode', mode, '--allow-downloads', '--database-restore'])

    def test_event_driven_regressions_and_timer_inventory_are_mandatory(self):
        for name in ('workers', 'upgrade', 'efficiency'):
            self.assertIn(f'scripts/validation/test_event_driven_{name}.py', recovery_checks.PERSISTENCE_TESTS)
        self.assertIn('scripts/validation/test_background_polling_inventory.py', recovery_checks.HOST_CHECKS.values())
        self.assertIn('scripts/validation/background_polling_inventory.json', recovery_checks.REQUIRED_HELPERS)
        self.assertIn('scripts/validation/event_driven_measurement.py', recovery_checks.REQUIRED_HELPERS)

    def test_obsolete_image_override_is_rejected_before_execution(self):
        for current in ({}, {'IACS_VALIDATION_BACKEND_IMAGE': 'current-image'}):
            with self.subTest(current=current):
                with patch.dict('validate.os.environ', current | {'PHASE1_BACKEND_IMAGE': 'obsolete-image'}), \
                     patch('sys.stderr', new_callable=io.StringIO) as stderr, \
                     self.assertRaises(SystemExit) as error:
                    arguments(['--mode', 'snapshot'])
                self.assertEqual(error.exception.code, 2)
                self.assertIn('use IACS_VALIDATION_BACKEND_IMAGE', stderr.getvalue())

    def test_current_image_override_selects_the_backend_image(self):
        with patch.dict('validate.os.environ', {'IACS_VALIDATION_BACKEND_IMAGE': 'validation-tooling'}, clear=True):
            self.assertEqual(image_references(ROOT)['backend'], 'validation-tooling')

    def test_container_user_matches_bind_owner_without_restoring_capabilities(self):
        harness = object.__new__(Harness)
        harness.prefix = 'identity-probe'
        harness.owned = []
        harness.write = lambda *args: None
        with patch('validate.os.getuid', return_value=1001), patch('validate.os.getgid', return_value=1002):
            command = harness.container('python-deps', 'inert-image', ['true'])
            self.assertEqual(command[command.index('--label') + 1], 'iacs.validation=identity-probe')
            self.assertEqual(command[command.index('--user') + 1], '1001:1002')
            self.assertEqual(command[command.index('--cap-drop') + 1], 'ALL')
            self.assertNotIn('--cap-add', command)
            for name in ('postgres', 'redis'):
                with self.subTest(name=name):
                    service = harness.container(name, 'inert-image', ['true'])
                    self.assertEqual(service[service.index('--user') + 1], '1001:1002')
                    self.assertEqual(service[service.index('--cap-drop') + 1], 'ALL')
                    self.assertNotIn('--cap-add', service)

    def test_every_validation_test_has_one_explicit_execution_class(self):
        self.assertEqual(recovery_checks.inventory_errors(ROOT), [])

    def test_full_defaults_include_critical_recovery_and_the_known_simulation_path(self):
        args = arguments(['--mode', 'full', '--allow-downloads'])
        selected = dict(recovery_checks.persistence_checks(args))
        required = {
            'test_access_pipeline.py', 'test_feature_retirement.py',
            'test_confirmed_notifications.py', 'test_movement_admission.py',
            'test_visitor_reservation_recovery.py', 'test_automation_admission_order.py',
            'test_delivery_schema_compatibility.py', 'test_access_device_command_journal.py',
        }
        self.assertTrue(required <= {Path(path).name for path in selected})
        self.assertEqual(selected['scripts/validation/test_recovery_boundaries.py'], 'diagnostic')
        self.assertEqual(recovery_checks.schema_checks(args), ['scripts/validation/test_schema_contract.py'])

    def test_explicit_selections_are_additive_and_duplicate_paths_run_once(self):
        default = arguments(['--mode', 'full', '--allow-downloads'])
        args = arguments(['--mode', 'full', '--allow-downloads', '--diagnostic', 'scripts/validation/test_access_pipeline.py',
                          '--persistence-test', 'scripts/validation/test_additional.py',
                          '--schema-check', 'scripts/validation/test_schema_contract.py'])
        selected = recovery_checks.persistence_checks(args)
        self.assertEqual(len(selected), len(recovery_checks.persistence_checks(default)) + 1)
        self.assertEqual(len(selected), len({path for path, _ in selected}))
        self.assertIn(('scripts/validation/test_additional.py', 'persistence'), selected)
        self.assertEqual(recovery_checks.schema_checks(args), recovery_checks.schema_checks(default))

    def test_full_snapshot_requires_new_helpers_host_checks_and_all_executed_files(self):
        args = arguments(['--mode', 'full', '--allow-downloads', '--include', 'backend/app/synthetic_new.py'])
        selected = set(recovery_checks.required_sources(args))
        expected = set(list(recovery_checks.HOST_CHECKS.values()) + recovery_checks.REQUIRED_HELPERS + recovery_checks.SCHEMA_CHECKS)
        expected.update(path for path, _ in recovery_checks.persistence_checks(args))
        self.assertTrue(expected <= selected)
        self.assertIn('backend/app/synthetic_new.py', selected)

    def test_snapshot_mode_does_not_require_runtime_suites(self):
        args = arguments(['--check-only', '--include', 'backend/app/synthetic_new.py'])
        self.assertEqual(recovery_checks.required_sources(args), ['backend/app/synthetic_new.py'])

    def test_unclassified_full_check_is_refused_before_snapshot_or_docker(self):
        args = arguments(['--mode', 'full', '--allow-downloads'])
        with patch('validate.inventory_errors', return_value=['Unclassified validation test: synthetic.py']), \
             patch('validate.discover_sources') as discover, \
             patch.object(Harness, 'production_state') as production, patch('sys.stderr'):
            self.assertEqual(run(args), 2)
        discover.assert_not_called()
        production.assert_not_called()

    def test_suite_names_are_bounded_unique_and_cannot_select_a_foreign_database(self):
        identities = [recovery_checks.suite_identity('iacs-validation-' + 'a' * 12, index) for index in range(1, 1000)]
        self.assertEqual(len(set(identities)), 999)
        self.assertEqual(identities[0], ('suite-001', 'iacs_validation_aaaaaaaaaaaa_s001'))
        self.assertTrue(all(len(database.encode()) <= 63 for _, database in identities))
        for prefix, index in [('iacs-postgres', 1), ('iacs-validation-' + 'a' * 12, 0),
                              ('iacs-validation-' + 'a' * 12, 1000), ('iacs-validation-../escape', 1),
                              ('iacs-p1-' + 'a' * 12, 1)]:
            with self.subTest(prefix=prefix, index=index), self.assertRaises(ValueError):
                recovery_checks.suite_identity(prefix, index)

    def test_pytest_artifacts_and_temporary_files_stay_under_a_unique_results_child(self):
        command = recovery_checks.pytest_arguments('suite-001', ['/workspace/scripts/validation/test_persistence.py'])
        self.assertIn('--basetemp=/results/suite-001/tmp', command)
        self.assertIn('--junitxml=/results/suite-001/junit.xml', command)
        self.assertIn('/workspace/scripts/validation/test_persistence.py', command)
        for invalid in ('../escape', '', '/results', 'has space'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                recovery_checks.pytest_arguments(invalid)

    def test_ci_explicitly_runs_full_inventory_and_uploads_curated_recovery_evidence(self):
        workflow = (ROOT / '.github/workflows/project-checks.yml').read_text()
        step = workflow.split('name: Run full isolated validation', 1)[1]
        step = step.split('      - name:', 1)[0]
        self.assertIn('scripts/validation/validate.py --mode full --allow-downloads', step)
        self.assertIn('IACS_VALIDATION_BACKEND_IMAGE: iacs-backend:ci-runtime', workflow)
        self.assertEqual(workflow.count('"scripts/validation/**"'), 2)
        self.assertNotIn('--diagnostic', step)
        self.assertNotIn('--persistence-test', step)
        self.assertNotIn('--schema-check', step)
        self.assertIn('python3 scripts/validation/ci_evidence.py', workflow)
        self.assertIn('path: ${{ runner.temp }}/iacs-upload-evidence', workflow)
        self.assertNotIn('/artifacts/**', workflow)


class FocusedSelectionTests(unittest.TestCase):
    def test_draft_defaults_to_only_the_requested_targets(self):
        unit = 'backend/tests/test_plate_lookup.py'
        path = recovery_checks.PERSISTENCE_TESTS[0]
        for deps in (['--allow-downloads'], ['--reuse-dependencies', '/prior']):
            with self.subTest(deps=deps):
                args = arguments([*deps, '--test', unit, '--test', path + '::test_one'])
                self.assertEqual(args.mode, 'focused')
                self.assertEqual(args.targets, {unit: [unit], path: [path + '::test_one']})
                self.assertEqual(recovery_checks.persistence_checks(args), [(path, 'persistence')])
                self.assertEqual(recovery_checks.schema_checks(args), [])
                self.assertFalse(args.database_restore)

    def test_contract_nodes_are_focused_unit_targets(self):
        path = 'backend/tests/contracts/test_workflow_contracts.py'
        node = path + '::test_example'
        args = arguments(['--test', node, '--allow-downloads'])
        self.assertEqual(args.targets, {path: [node]})
        self.assertEqual(recovery_checks.persistence_checks(args), [])
        with self.assertRaises(SystemExit), patch('sys.stderr', new_callable=io.StringIO):
            arguments(['--test', path.replace('contracts/', 'contracts/../'), '--allow-downloads'])

    def test_missing_draft_targets_cannot_start_a_full_run(self):
        for deps in (['--allow-downloads'], ['--reuse-dependencies', '/prior']):
            with self.subTest(deps=deps), patch('sys.stderr', new_callable=io.StringIO) as error:
                with self.assertRaises(SystemExit) as exit_:
                    arguments(deps)
                self.assertEqual(exit_.exception.code, 2)
                self.assertIn('--test', error.getvalue())
                self.assertIn('--mode full', error.getvalue())

    def test_full_file_and_nodes_are_grouped_without_broadening_other_files(self):
        path, other = recovery_checks.PERSISTENCE_TESTS[:2]
        args = arguments(['--mode', 'focused', '--allow-downloads', '--test', path + '::test_a',
                          '--test', other + '::TestCase::test_b[case]', '--test', path, '--test', path + '::test_c'])
        self.assertEqual(args.targets, {path: [path], other: [other + '::TestCase::test_b[case]']})
        self.assertEqual(recovery_checks.required_sources(args), [path, other])
        self.assertEqual(recovery_checks.persistence_checks(args), [(path, 'persistence'), (other, 'persistence')])

    def test_invalid_targets_and_modes_are_refused(self):
        for args in (['--mode', 'focused'], ['--mode', 'full', '--test', 'backend/tests/test_a.py'],
                     ['--test', 'backend/tests/test_a.py', '--database-restore'],
                     ['--mode', 'focused', '--test', '../backend/tests/test_a.py'],
                     ['--mode', 'focused', '--test', 'backend/tests/test_a.py::'],
                     ['--mode', 'focused', '--test', 'backend/tests/test_a.py', '--database-restore']):
            with self.subTest(args=args), patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit):
                arguments(['--allow-downloads', *args])

    def test_failed_changed_and_recent_files_move_up_without_dropping_or_duplicating(self):
        from suite_selection import prioritize, recent_suites
        suites = [('test_unrelated.py', 'diagnostic'), ('test_gate_commands.py', 'persistence'),
                  ('test_visitor.py', 'persistence'), ('test_recovery.py', 'persistence')]
        with tempfile.TemporaryDirectory() as folder:
            parent = Path(folder)
            run = parent / 'iacs-validation-history'
            run.mkdir()
            (run/'manifest.json').write_text(json.dumps({'repository': str(ROOT), 'mode': 'focused'}))
            (run/'persistence-suites.json').write_text(json.dumps([
                {'check': 'suite-001', 'path': suites[2][0]}, {'check': 'suite-002', 'path': suites[3][0]}]))
            (run/'checks.json').write_text(json.dumps({'suite-001': {'status': 'failed'}, 'suite-002': {'status': 'passed'}}))
            hints = recent_suites(ROOT, parent, parent/'current')
            self.assertEqual(prioritize(suites, ['backend/app/services/gate_commands.py'], *hints),
                             [suites[2], suites[3], suites[1], suites[0]])
            self.assertEqual(recent_suites(parent, parent, parent/'current'), (set(), set()))


class FullRunLockTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / 'synthetic-full.lock'

    def test_competing_full_run_fails_without_waiting_or_interrupting_the_owner(self):
        with validation_run_lock('full', lock_path=self.path):
            with self.assertRaisesRegex(ValidationRunBusyError, 'Another isolated validation run is active'):
                with validation_run_lock('full', lock_path=self.path):
                    self.fail('A second full run acquired the same slot')
        with validation_run_lock('full', lock_path=self.path):
            pass

    def test_exception_releases_the_owned_slot(self):
        with self.assertRaisesRegex(RuntimeError, 'synthetic'):
            with validation_run_lock('full', lock_path=self.path):
                raise RuntimeError('synthetic')
        with validation_run_lock('full', lock_path=self.path):
            pass

    def test_all_modes_share_the_same_slot(self):
        with validation_run_lock('full', lock_path=self.path):
            for mode in ('snapshot', 'db-free'):
                with self.assertRaises(ValidationRunBusyError):
                    with validation_run_lock(mode, lock_path=self.path):
                        self.fail('Concurrent validation admitted')

    def test_lock_refuses_a_symlink_without_changing_its_target(self):
        target = self.root / 'synthetic-target'
        target.write_text('unchanged')
        self.path.symlink_to(target)
        with self.assertRaises(OSError):
            with validation_run_lock('full', lock_path=self.path):
                self.fail('Followed a lock symlink')
        self.assertEqual(target.read_text(), 'unchanged')


class IsolatedCommandTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / 'source'
        self.source.mkdir()
        self.run = self.root / 'evidence'
        self.run.mkdir()
        self.args = arguments(['--mode', 'full', '--reuse-dependencies', str(self.root / 'deps')])
        self.harness = Harness(self.args, self.run, self.source)
        (self.root / 'js-deps' / 'node_modules').mkdir(parents=True)
        self.images = {name: 'sha256:' + str(index) * 64 for index, name in enumerate(('backend', 'node', 'postgres', 'redis'), 1)}
        self.calls = []
        self.fail = {}
        self.raise_at = None

    def execute(self):
        (self.run / 'manifest.json').write_text(json.dumps({'source_fingerprint': 'synthetic-source-fingerprint'}))

        def check(name, command, *args, **kwargs):
            if '-m' in command and 'pytest' in command:
                self.assertTrue((self.run / 'artifacts' / name).is_dir(),
                                'Pytest evidence parent must exist before execution')
            self.calls.append((name, command, kwargs))
            if name == self.raise_at:
                raise RuntimeError('synthetic suite process failure')
            code = self.fail.get(name, 0)
            self.harness.results[name] = code
            return code

        with ExitStack() as patches:
            patches.enter_context(patch('validate.image_references', return_value=self.images))
            patches.enter_context(patch.object(self.harness, 'image', side_effect=lambda image: image))
            patches.enter_context(patch.object(self.harness, 'dependencies', return_value=(self.root / 'python-deps', self.root / 'js-deps')))
            patches.enter_context(patch.object(self.harness, 'check', side_effect=check))
            restore = patches.enter_context(patch('database_restore.run_rehearsal',
                side_effect=lambda *args: self.calls.append(('database-restore', [], {}))))
            self.harness.execute()
        return restore

    def test_nonfatal_failure_reports_log_immediately_and_retains_check_time(self):
        from unittest.mock import Mock
        self.harness.storage = Mock(cleaning=False)
        with patch('validate.subprocess.Popen') as popen, patch('sys.stderr', new_callable=io.StringIO) as error, \
             patch('validate.time.monotonic', side_effect=[20, 21, 24.5]):
            popen.return_value.wait.return_value = 1
            self.assertEqual(self.harness.check('ruff', ['synthetic']), 1)
        self.assertIn(str(self.run / 'ruff.log'), error.getvalue())
        check = json.loads((self.run / 'checks.json').read_text())['ruff']
        self.assertEqual(check['status'], 'failed')
        self.assertEqual(check['elapsed_seconds'], 4.5)

    def test_focused_node_uses_migrated_clone_and_only_selected_pytest_node(self):
        path = recovery_checks.PERSISTENCE_TESTS[0]
        target = path + '::test_synthetic'
        self.harness.args = arguments(['--mode', 'focused', '--test', target, '--allow-downloads'])
        self.execute()
        commands = {name: cmd for name, cmd, _ in self.calls}
        self.assertIn('/workspace/' + target, commands['suite-001'])
        for name in ['isolation-db-free', 'isolation-persistence', 'migration-up', 'suite-001-create', 'suite-001-drop']:
            self.assertIn(name, commands)
        for name in ['backend-tests', 'frontend-tests', 'suite-002', 'schema-check-1']:
            self.assertNotIn(name, commands)

    def test_python_only_preparation_checks_exact_locks_and_cannot_supply_full(self):
        from validate import verify_dependency_manifests
        self.harness.args = arguments(['--test', 'backend/tests/test_plate_lookup.py', '--allow-downloads'])
        self.harness.snapshot = ROOT
        with patch.object(self.harness, 'check') as checks:
            deps, js = self.harness.dependencies({'backend': self.images['backend']})
        self.assertEqual([c.args[0] for c in checks.call_args_list],
                         ['python-dependencies', 'python-lock-check', 'python-identity', 'uv-identity'])
        self.assertFalse(js.exists())
        (deps / '.venv').mkdir()
        verify_dependency_manifests(ROOT, self.run, frontend=False)
        with self.assertRaises(ValueError):
            verify_dependency_manifests(ROOT, self.run)
        (deps / 'uv.lock').write_text('drift')
        with self.assertRaises(ValueError):
            verify_dependency_manifests(ROOT, self.run, frontend=False)

    def test_focused_unit_skips_database_and_broad_checks(self):
        self.harness.args = arguments(['--test', 'backend/tests/test_plate_lookup.py', '--allow-downloads'])
        self.execute()
        commands = {name: cmd for name, cmd, _ in self.calls}
        self.assertIn('/workspace/backend/tests/test_plate_lookup.py', commands['focused-unit-tests'])
        self.assertEqual(set(json.loads((self.run / 'images.json').read_text())), {'backend'})
        self.assertNotIn('postgres-start', commands)
        self.assertNotIn('backend-tests', commands)

    def test_full_checks_skip_unrequested_restore_and_keep_database_coverage(self):
        restore = self.execute()
        restore.assert_not_called()
        self.assertEqual(self.harness.checks['database-restore']['status'], 'not_attempted')
        self.assertIn('--database-restore', self.harness.checks['database-restore']['reason'])
        names = [name for name, _, _ in self.calls]
        self.assertIn('migration-check', names)
        self.assertIn('schema-check-1', names)
        for index, _ in enumerate(recovery_checks.persistence_checks(self.args), 1):
            name, _ = recovery_checks.suite_identity(self.harness.prefix, index)
            self.assertIn(name, names)
            self.assertIn(name + '-drop', names)

    def test_requested_restore_runs_after_migration_before_any_test_clone(self):
        self.args.database_restore = True
        restore = self.execute()
        restore.assert_called_once()
        names = [name for name, _, _ in self.calls]
        self.assertLess(names.index('migration-check'), names.index('database-restore'))
        self.assertLess(names.index('database-restore'), names.index('suite-001-create'))
        self.assertIn('schema-check-1', names)
        arguments_ = restore.call_args.args
        self.assertIs(arguments_[0], self.harness)
        self.assertEqual(arguments_[1], self.images)
        self.assertEqual(arguments_[-1], 'container:' + self.harness.prefix + '-postgres')

    def test_every_file_has_a_clean_clone_redis_namespace_retained_temp_and_image_identity(self):
        self.execute()
        commands = {name: command for name, command, _ in self.calls}
        suites = recovery_checks.persistence_checks(self.args)
        databases = set()
        for index, (relative, _) in enumerate(suites, 1):
            name, database = recovery_checks.suite_identity(self.harness.prefix, index)
            command = commands[name]
            databases.add(database)
            self.assertIn('/workspace/' + relative, command)
            self.assertIn('IACS_DATABASE_URL=postgresql+asyncpg://validation:synthetic-validation-only@127.0.0.1:5432/' + database, command)
            self.assertIn(f'IACS_REDIS_URL=redis://127.0.0.1:6379/{index}', command)
            self.assertIn('IACS_RECOVERY_PROBES=synthetic-only', command)
            self.assertIn('IACS_IMAGE_IDENTITY=' + self.images['backend'], command)
            self.assertIn('IACS_SOURCE_IDENTITY=synthetic-source-fingerprint', command)
            self.assertIn(f'--basetemp=/results/{name}/tmp', command)
            self.assertIn(f'--junitxml=/results/{name}/junit.xml', command)
            self.assertIn(f'{self.source}:/workspace:ro', command)
            self.assertNotIn('--publish', command)
            for suffix in ('-create', '-drop'):
                client = commands[name + suffix]
                self.assertIn(self.images['postgres'], client)
                self.assertIn('container:' + self.harness.prefix + '-postgres', client)
                self.assertEqual(client[-1], database)
                self.assertNotIn('--force', client)
            self.assertIn('--template=' + self.harness.prefix.replace('-', '_'), commands[name + '-create'])
        self.assertEqual(len(databases), len(suites))
        self.assertEqual(commands['redis-start'][-2:], ['--databases', str(len(suites) + 1)])

    def test_assertion_failure_keeps_cleanup_and_later_required_suites(self):
        self.fail['suite-001'] = 1
        self.execute()
        names = [name for name, _, _ in self.calls]
        self.assertLess(names.index('suite-001'), names.index('suite-001-drop'))
        self.assertLess(names.index('suite-001-drop'), names.index('suite-002-create'))
        self.assertEqual(self.harness.results['suite-001'], 1)

    def test_process_exception_still_drops_its_owned_suite_database(self):
        self.raise_at = 'suite-001'
        with self.assertRaisesRegex(RuntimeError, 'synthetic suite process failure'):
            self.execute()
        self.assertIn('suite-001-drop', [name for name, _, _ in self.calls])

    def test_failed_clone_is_not_run_or_dropped_and_does_not_hide_its_failure(self):
        self.fail['suite-001-create'] = 1
        self.execute()
        names = [name for name, _, _ in self.calls]
        self.assertNotIn('suite-001', names)
        self.assertNotIn('suite-001-drop', names)
        self.assertIn('suite-002', names)
        self.assertEqual(self.harness.results['suite-001-create'], 1)
        self.assertEqual(self.harness.checks['suite-001']['status'], 'not_attempted')

    def test_failed_migration_never_clones_or_runs_schema_dependent_pytest(self):
        self.args.database_restore = True
        self.fail['migration-up'] = 1
        restore = self.execute()
        restore.assert_not_called()
        self.assertFalse(any(name.startswith('suite-') for name, _, _ in self.calls))
        for index, _ in enumerate(recovery_checks.persistence_checks(self.args), 1):
            name, _ = recovery_checks.suite_identity(self.harness.prefix, index)
            self.assertEqual(self.harness.checks[name]['status'], 'not_attempted')


if __name__ == '__main__':
    unittest.main()
