#!/usr/bin/env python3
"""Sequential disposable checks; never use production Compose or exec wrappers."""
import argparse
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from storage import StorageGuard, StorageViolation, all_container_mounts, docker_free_probe, remove_disposable, validation_interrupts

from source_snapshot import changed_snapshot_sources, copy_sources, discover_sources, source_file, source_fingerprint
from suite_selection import changed_files, focused_targets, prioritize, recent_suites
from type_targets import classified_modules, type_commands
from recovery_checks import (
    DIAGNOSTIC_TESTS, HOST_CHECKS, PERSISTENCE_TESTS, inventory_errors, persistence_checks, pytest_arguments,
    required_sources, schema_checks, suite_identity,
)

ROOT = Path(__file__).resolve().parents[2]
PRODUCTION = ['iacs-backend', 'iacs-frontend', 'iacs-postgres', 'iacs-redis', 'iacs-updater']
LINT_COMMANDS = {
    "ruff": ["-m", "ruff", "check", "--no-cache", "app"],
    "test-names": ["-m", "ruff", "check", "--no-cache", "--select", "F821", "tests", "../scripts/validation"],
}

LINT_COMMANDS.update(type_commands(ROOT))


def arguments(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--include', action='append', default=[], metavar='REPO_RELATIVE_FILE',
                        help='Require a safe new/ignored source or fixture file in the snapshot.')
    parser.add_argument('--evidence-root', type=Path,
                        default=Path.home() / 'Documents' / 'IACS Regression Baselines')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--mode', choices=('snapshot', 'db-free', 'focused', 'full'), default='focused',
                       help='focused (default) runs selected draft tests. Full runs the release/CI inventory. '
                            'Snapshot only captures source. DB-free excludes services and migrations.')
    modes.add_argument('--check-only', dest='mode', action='store_const', const='snapshot', help='Alias for --mode snapshot.')
    modes.add_argument('--no-migrations', dest='mode', action='store_const', const='db-free', help='Alias for --mode db-free.')
    parser.add_argument('--reuse-dependencies', type=Path, metavar='PRIOR_RUN',
                        help='Verify and mount an existing dependency preparation read-only; no package copy.')
    parser.add_argument('--retain-dependencies', action='store_true',
                        help='Retain a newly verified preparation for later read-only reuse; otherwise remove it after cleanup.')
    parser.add_argument('--allow-downloads', action='store_true',
                        help='Allow image pulls and exact-lock dependency installation in manifest-only containers.')
    parser.add_argument('--diagnostic', action='append', default=[], metavar='REPO_RELATIVE_TEST',
                        help='Run an additional inert pytest diagnostic separately; failures remain failures.')
    parser.add_argument('--test', action='append', default=[], metavar='FILE[::NODE]',
                        help='In focused mode, select a backend unit file or registered isolated suite, optionally one pytest node. Repeatable.')
    parser.add_argument('--persistence-test', action='append', default=[], metavar='REPO_RELATIVE_TEST',
                        help='Add a pytest file; each file uses its own disposable database and Redis namespace.')
    parser.add_argument('--schema-check', action='append', default=[], metavar='REPO_RELATIVE_SCRIPT',
                        help='Run a schema-check CLI inside the disposable database namespace.')
    parser.add_argument('--database-restore', action='store_true',
                        help='Opt in to the synthetic pg_dump/pg_restore rehearsal; requires --mode full.')
    args = parser.parse_args(argv)
    if 'PHASE1_BACKEND_IMAGE' in os.environ:
        parser.error('PHASE1_BACKEND_IMAGE is no longer supported; use IACS_VALIDATION_BACKEND_IMAGE')
    if args.retain_dependencies and (not args.allow_downloads or args.reuse_dependencies or args.mode == 'snapshot'):
        parser.error('--retain-dependencies requires a new --allow-downloads preparation')
    if args.mode != 'full' and (args.diagnostic or args.persistence_test or args.schema_check or args.database_restore):
        parser.error('Diagnostics, persistence tests, schema checks and restore rehearsals require --mode full')
    if args.mode == 'focused' and not args.test:
        parser.error('Select a draft test with --test FILE[::NODE] or request the complete run with --mode full')
    if args.test and args.mode != 'focused':
        parser.error('--test is for focused mode only and cannot filter a full run')
    try:
        args.targets = focused_targets(args.test, PERSISTENCE_TESTS + DIAGNOSTIC_TESTS)
    except ValueError as exc:
        parser.error(str(exc))
    if args.mode != 'snapshot' and not (args.reuse_dependencies or args.allow_downloads):
        parser.error('Execution requires --reuse-dependencies or explicit --allow-downloads for exact locks')
    return args


class ValidationRunBusyError(RuntimeError):
    """Another full harness owns this host's bounded execution slot."""


@contextmanager
def validation_run_lock(mode, *, lock_path=None):
    """Fail clearly instead of overlapping full runs or interrupting another run."""
    path = lock_path or Path(tempfile.gettempdir()) / f'iacs-validation-full-{os.getuid()}.lock'
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValidationRunBusyError(f'Another isolated validation run is active on this host ({path}); retry after it finishes.') from exc
        yield
    finally:
        os.close(descriptor)


def manifest_hashes(snapshot, *, frontend=True):
    paths = ['backend/pyproject.toml', 'backend/uv.lock', 'frontend/package.json', 'frontend/package-lock.json']
    return {relative: hashlib.sha256((snapshot / relative).read_bytes()).hexdigest() for relative in paths if frontend or relative.startswith('backend/')}


def verify_dependency_manifests(snapshot, previous, *, frontend=True):
    """Refuse drift before importing or executing a reused dependency environment."""
    expected = manifest_hashes(snapshot, frontend=frontend)
    for relative, digest in expected.items():
        folder = 'python-deps' if relative.startswith('backend/') else 'js-deps'
        candidate = previous / folder / Path(relative).name
        if candidate.is_symlink() or not candidate.is_file():
            raise ValueError(f'Missing/non-regular dependency manifest: {candidate}')
        if hashlib.sha256(candidate.read_bytes()).hexdigest() != digest:
            raise ValueError(f'Reused dependency manifest differs from snapshot: {relative}')
    environments = ['python-deps/.venv']
    if frontend:
        environments.append('js-deps/node_modules')
    for relative in environments:
        if not (previous / relative).is_dir() or (previous / relative).is_symlink():
            raise ValueError(f'Missing/non-directory dependency environment: {relative}')
    return expected


def image_references(snapshot):
    """Read only the literal pinned image declarations; do not evaluate Compose."""
    dockerfile = (snapshot / 'frontend/Dockerfile').read_text()
    compose = (snapshot / 'docker-compose.yml').read_text()
    patterns = {
        'node': (dockerfile, r'^FROM\s+(node:[^\s]+@sha256:[0-9a-f]{64})(?:\s|$)'),
        'postgres': (compose, r'^\s+image:\s+(pgvector/pgvector:[^\s]+@sha256:[0-9a-f]{64})\s*$'),
        'redis': (compose, r'^\s+image:\s+(redis:[^\s]+@sha256:[0-9a-f]{64})\s*$'),
    }
    refs = {}
    for name, (content, pattern) in patterns.items():
        matches = re.findall(pattern, content, re.MULTILINE)
        if len(matches) != 1:
            raise ValueError(f'Expected one literal pinned {name} image in snapshot')
        refs[name] = matches[0]
    refs['backend'] = os.environ.get('IACS_VALIDATION_BACKEND_IMAGE', 'intelligentaccesssystem-backend:latest')
    return refs


def validate_resource_paths(evidence, reuse, production):
    """Check proposed paths before creating directories or copying source/deps."""
    for row in production['containers']:
        for mount in row['Mounts']:
            if mount['Type'] != 'bind':
                continue
            source = Path(mount['Source']).resolve()
            for candidate in (evidence, reuse):
                if candidate is not None:
                    candidate = candidate.expanduser().resolve()
                    if candidate.is_relative_to(source) or source.is_relative_to(candidate):
                        raise ValueError('Evidence/dependency directory overlaps production bind mount')


class Harness:
    def __init__(self, args, run, snapshot):
        self.args, self.run, self.snapshot = args, run, snapshot
        self.prefix = 'iacs-validation-' + uuid.uuid4().hex[:12]
        self.owned, self.results, self.checks = [], {}, {}
        self.storage = None
        self.disposable = []

    def write(self, name, data):
        (self.run / name).write_text(json.dumps(data, indent=2) + '\n')

    def capture(self, *command):
        process = subprocess.Popen(command, cwd=self.snapshot, text=True,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        deadline = time.monotonic() + 60
        try:
            while True:
                if self.storage:
                    self.storage.check()
                try:
                    output, error = process.communicate(timeout=1)
                    if process.returncode:
                        raise subprocess.CalledProcessError(process.returncode, command, output, error)
                    return output.strip()
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= deadline:
                        raise
        except BaseException:
            self._kill(process)
            raise

    @staticmethod
    def _kill(process):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()

    def begin_storage(self):
        if self.storage is None:
            before = self.production_state()
            validate_resource_paths(self.run.parent, self.args.reuse_dependencies, before)
            probe = None if self.args.mode == 'snapshot' else docker_free_probe(image_references(ROOT)['backend'])
            self.storage = StorageGuard(self.run.parent, self.args.reuse_dependencies, vm_probe=probe)
        try:
            self.storage.check(force=True)
        except StorageViolation:
            self.results['storage_abort'] = 1
            raise

    def own_disposable(self, path):
        self.disposable.append(path)
        self.write('disposable-owned.json', list(map(str, self.disposable)))

    def production_state(self):
        names = set(self.capture('docker', 'ps', '-a', '--format', '{{.Names}}').splitlines())
        present = sorted(names.intersection(PRODUCTION))
        rows = json.loads(self.capture('docker', 'inspect', *present)) if present else []
        return {'missing': sorted(set(PRODUCTION) - names), 'containers': [
            {k: row[k] for k in ('Id', 'Name', 'Image')} | {
                'Mounts': sorted(row['Mounts'], key=lambda mount: mount['Destination']),
                'StartedAt': row['State']['StartedAt'], 'RestartCount': row['RestartCount'],
                'Running': row['State']['Running']} for row in rows]}

    def check(self, name, command, required=False, timeout=1200, classification='static'):
        if self.storage and self.storage.cleaning:
            raise StorageViolation('Run is stopping; no further checks may allocate resources')
        started = time.monotonic()
        self.begin_storage()
        print(name, flush=True)
        self.checks[name] = {'command': command, 'cwd': str(self.snapshot),
                             'classification': classification, 'status': 'running'}
        self.write('checks.json', self.checks)
        code = 1
        with (self.run / (name + '.log')).open('w') as log:
            process = subprocess.Popen(command, cwd=self.snapshot, stdout=log,
                                       stderr=subprocess.STDOUT, start_new_session=True)
            try:
                deadline = time.monotonic() + timeout
                while True:
                    self.storage.check()
                    try:
                        code = process.wait(timeout=1)
                        break
                    except subprocess.TimeoutExpired:
                        if time.monotonic() >= deadline:
                            raise
            except (subprocess.TimeoutExpired, KeyboardInterrupt, StorageViolation) as exc:
                self._kill(process)
                code = 125 if isinstance(exc, StorageViolation) else 124
                if isinstance(exc, StorageViolation):
                    self.results['storage_abort'] = 1
                    # Killing the CLI alone leaves detached/container writes alive.
                    self.cleanup()
                raise
            finally:
                self.results[name] = code
                self.checks[name]['status'] = 'passed' if code == 0 else 'failed'
                self.checks[name]['exit_code'] = code
                self.checks[name]['elapsed_seconds'] = round(time.monotonic() - started, 3)
                self.write('checks.json', self.checks)
                self.write('results.json', self.results)
        if code:
            message = f'{name} failed ({code}). See {log.name}'
            if required:
                raise RuntimeError(message)
            print(message, file=sys.stderr, flush=True)
        return code

    def skip(self, name, reason):
        self.checks[name] = {'status': 'not_attempted', 'reason': reason}
        self.write('checks.json', self.checks)

    def image(self, ref):
        try:
            identity = self.capture('docker', 'image', 'inspect', ref, '--format', '{{.Id}}')
        except subprocess.CalledProcessError:
            if not self.args.allow_downloads:
                raise RuntimeError(f'Image unavailable locally; downloads not authorized: {ref}') from None
            name = 'pull-' + ref.split(':')[0].replace('/', '-')
            self.check(name, ['docker', 'pull', ref], True, classification='dependency-setup')
            identity = self.capture('docker', 'image', 'inspect', ref, '--format', '{{.Id}}')
        if self.storage:
            self.storage.images[identity] = int(self.capture('docker', 'image', 'inspect', identity, '--format', '{{.Size}}'))
            self.storage.check(force=True)
        return identity

    def container(self, name, img, command, *, mounts=(), env=None, network='none', work='/tmp', detached=False):
        cname = self.prefix + '-' + name
        self.owned.append(cname)
        self.write('owned-containers.json', self.owned)
        command_line = ['docker', 'run', '--pull=never', '--name', cname, '--label', 'iacs.validation=' + self.prefix,
                        '--network', network, '--cpus', '1', '--memory', '1536m', '--pids-limit', '256',
                        '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges', '--no-healthcheck',
                        '--user', f'{os.getuid()}:{os.getgid()}', '--workdir', work]
        # PostgreSQL supports arbitrary non-root UIDs. Keep its private data
        # owned by the runner so Linux accounting and cleanup can traverse it.
        for source, dest, mode in mounts:
            command_line += ['-v', f'{source}:{dest}:{mode}']
        for key, value in (env or {}).items():
            command_line += ['-e', f'{key}={value}']
        if detached:
            command_line += ['-d']
        return command_line + ['--entrypoint', command[0], img, *command[1:]]

    def cleanup(self):
        if getattr(self, 'storage', None):
            self.storage.cleaning = True
        failures = []
        for name in reversed(self.owned):
            try:
                found = subprocess.run(['docker', 'inspect', name], capture_output=True, text=True, timeout=30)
                if found.returncode:
                    continue
                row = json.loads(found.stdout)[0]
                if (row['Config'].get('Labels') or {}).get('iacs.validation') != self.prefix:
                    failures.append(name)
                    continue
                result = subprocess.run(['docker', 'rm', '-f', '-v', name], capture_output=True, timeout=30)
                if result.returncode:
                    failures.append(name)
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                failures.append(f'{name}: {type(exc).__name__}')
        try:
            remaining = self.capture('docker', 'ps', '-aq', '--filter', 'label=iacs.validation=' + self.prefix)
        except (OSError, subprocess.SubprocessError):
            remaining = 'inspection_failed'
        self.results['cleanup'] = int(bool(failures or remaining))
        def receipt(name, data):
            try:
                self.write(name, data)
            except OSError:
                # Drain/delete owned disposable state even if a full disk prevents receipts.
                self.results['cleanup_evidence'] = 1
        receipt('cleanup.json', {'failures': failures, 'remaining': remaining})
        if getattr(self, 'storage', None):
            receipt('storage.json', self.storage.record())
        if not self.results['cleanup'] and getattr(self, 'disposable', None):
            try:
                removed = remove_disposable(self.run, self.disposable, all_container_mounts())
                receipt('disposable-cleanup.json', {'removed': removed, 'preserved': 'source, logs, artifacts and designated preparation'})
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                self.results['cleanup'] = 1
                receipt('disposable-cleanup.json', {'error': type(exc).__name__, 'removed': []})

    def dependencies(self, images):
        frontend = 'node' in images
        python_deps, js_deps = self.run / 'python-deps', self.run / 'js-deps'
        if self.args.reuse_dependencies:
            previous = self.args.reuse_dependencies.resolve()
            verify_dependency_manifests(self.snapshot, previous, frontend=frontend)
            previous_images = json.loads((previous / 'images.json').read_text())
            for name in ('backend', 'node') if frontend else ('backend',):
                if previous_images.get(name) != images[name]:
                    raise ValueError(f'Reused {name} image identity does not match this run')
            python_deps, js_deps = previous / 'python-deps', previous / 'js-deps'
        else:
            for directory, source, names in (
                (python_deps, 'backend', ('pyproject.toml', 'uv.lock')),
                (js_deps, 'frontend', ('package.json', 'package-lock.json')),
            ):
                if source == 'frontend' and not frontend:
                    continue
                directory.mkdir()
                self.own_disposable(directory)
                for name in names:
                    shutil.copy2(self.snapshot / source / name, directory / name)
            self.check('python-dependencies', self.container('python-deps', images['backend'],
                ['uv', 'sync', '--locked', '--extra', 'dev', '--no-install-project', '--python', '/usr/local/bin/python'],
                mounts=[(python_deps, '/deps', 'rw')], env={'UV_PROJECT_ENVIRONMENT': '/deps/.venv', 'UV_CACHE_DIR': '/tmp/uv-cache'},
                network='bridge', work='/deps'), True, classification='dependency-setup')
            if frontend:
                self.check('frontend-dependencies', self.container('js-deps', images['node'],
                    ['npm', 'ci', '--ignore-scripts', '--no-audit', '--no-fund'],
                    mounts=[(js_deps, '/deps', 'rw')], env={'npm_config_cache': '/tmp/npm-cache'}, network='bridge', work='/deps'),
                    True, classification='dependency-setup')
        self.check('python-lock-check', self.container('python-lock-check', images['backend'],
            ['uv', 'sync', '--locked', '--offline', '--check', '--extra', 'dev', '--no-install-project', '--python', '/usr/local/bin/python'],
            mounts=[(python_deps, '/deps', 'ro')], env={'UV_PROJECT_ENVIRONMENT': '/deps/.venv', 'UV_CACHE_DIR': '/tmp/uv-cache'}, work='/deps'),
            True, classification='dependency-verification')
        python_identity = "import importlib.metadata as m,json,platform,sys; print(json.dumps({'python':sys.version,'platform':platform.platform(),'packages':sorted([(d.metadata['Name'],d.version) for d in m.distributions()])},indent=2))"
        self.check('python-identity', self.container('python-identity', images['backend'],
            ['/deps/.venv/bin/python', '-c', python_identity], mounts=[(python_deps, '/deps', 'ro')]),
            True, classification='dependency-verification')
        self.check('uv-identity', self.container('uv-identity', images['backend'], ['uv', '--version']),
            True, classification='dependency-verification')
        if frontend:
            self.check('frontend-lock-check', self.container('frontend-lock-check', images['node'],
                ['node', '-e', NODE_LOCK_CHECK], mounts=[(js_deps, '/deps', 'ro')], work='/deps'),
                True, classification='dependency-verification')
            self.check('frontend-tree-check', self.container('frontend-tree-check', images['node'],
                ['npm', 'ls', '--all', '--json'], mounts=[(js_deps, '/deps', 'ro')], work='/deps'),
                True, classification='dependency-verification')
            self.check('npm-identity', self.container('npm-identity', images['node'], ['npm', '--version']),
                True, classification='dependency-verification')
        self.write('dependencies.json', {'manifests': manifest_hashes(self.snapshot, frontend=frontend),
                   'reused_from': str(self.args.reuse_dependencies) if self.args.reuse_dependencies else None,
                   'verification': 'exact manifests; read-only preparation; offline uv sync --check'
                       + ('; installed npm lock versions and tree' if frontend else ''),
                   'identities': ['python-identity.log', 'uv-identity.log']
                       + (['frontend-lock-check.log', 'npm-identity.log'] if frontend else [])})
        if self.args.retain_dependencies:
            self.disposable = [p for p in self.disposable if p not in (python_deps, js_deps)]
            self.write('retained-preparation.json', {'path': str(self.run), 'images': images,
                       'manifests': manifest_hashes(self.snapshot, frontend=frontend), 'policy': 'Keep one preparation per required lock/runtime identity.'})
        return python_deps, js_deps

    def db_free_checks(self, backend_check, images, jsdeps):
        for name, relative in HOST_CHECKS.items():
            backend_check(name, ['/workspace/' + relative], True)
        backend_check('architecture-boundaries', ['/workspace/scripts/architecture/check_boundaries.py'],
                      classification='static')
        backend_check('compile', ['-c', "import pathlib; files=list(pathlib.Path('app').rglob('*.py'))+list(pathlib.Path('tests').rglob('*.py')); [compile(p.read_bytes(),str(p),'exec') for p in files]; print(len(files),'files compiled')"])
        backend_check('workflow-contracts', ['-m', 'app.services.workflows.export_contracts', '--check'],
                      classification='static')
        backend_check('backend-tests', pytest_arguments('backend-tests'))
        for name, command in LINT_COMMANDS.items():
            backend_check(name, command)
        # A small writable package-link directory keeps Vite/Vitest caches out of
        # the shared preparation (.vite, .vite-temp and result caches included).
        cache = self.run / 'frontend-cache'
        cache.mkdir()
        self.own_disposable(cache)
        links = cache / 'node_modules'
        links.mkdir()
        for package in (jsdeps / 'node_modules').iterdir():
            if package.name not in {'.vite', '.vite-temp', '.cache'}:
                (links / package.name).symlink_to('/deps/node_modules/' + package.name)
        for name, command in [('frontend-tests', ['npm', 'test', '--', '--maxWorkers=1']), ('frontend-build', ['npm', 'run', 'build'])]:
            self.check(name, self.container(name, images['node'], command,
                mounts=[(self.snapshot / 'frontend', '/frontend', 'rw'), (jsdeps, '/deps', 'ro'),
                        (links, '/frontend/node_modules', 'rw')],
                work='/frontend'), classification='db-free')
        plugin = Path.home() / '.docker/cli-plugins/docker-compose'
        compose = ([shutil.which('docker-compose')] if shutil.which('docker-compose') else
                   [str(plugin)] if plugin.is_file() else ['docker', 'compose'])
        self.check('compose-config', ['env', '-i', 'PATH=' + os.environ['PATH'], 'HOME=' + str(self.run),
            *compose, '-f', str(self.snapshot / 'docker-compose.yml'), 'config', '--quiet'])

    def execute(self):
        references = image_references(self.snapshot)
        needs_database = self.args.mode == 'full' or (self.args.mode == 'focused' and persistence_checks(self.args))
        required = ['backend']
        if self.args.mode != 'focused':
            required.append('node')
        if needs_database:
            required.extend(('postgres', 'redis'))
        images = {name: self.image(references[name]) for name in required}
        self.write('images.json', images)
        self.write('image-references.json', references)
        deps, jsdeps = self.dependencies(images)
        for folder in ('runtime', 'logs', 'artifacts'):
            (self.run / folder).mkdir()
            if folder == 'runtime':
                self.own_disposable(self.run / folder)
        database = self.prefix.replace('-', '_')
        env = {'IACS_ENVIRONMENT': 'testing', 'IACS_VALIDATION_MODE': 'db-free',
               'IACS_DATABASE_URL': 'postgresql+asyncpg://validation:synthetic-validation-only@127.0.0.1:1/' + database,
               'IACS_REDIS_URL': 'redis://127.0.0.1:1/0', 'IACS_AUTO_CREATE_SCHEMA': 'false',
               'IACS_SEED_DEMO_DATA': 'false', 'IACS_AUTH_SECRET_KEY': 'validation-synthetic-auth-root-never-production',
               'IACS_DATA_DIR': '/isolated/runtime', 'IACS_LOG_DIR': '/isolated/logs', 'IACS_WORKSPACE_DIR': '/workspace',
               'IACS_IMAGE_IDENTITY': images['backend'],
               'IACS_SOURCE_IDENTITY': json.loads((self.run / 'manifest.json').read_text())['source_fingerprint'],
               'PYTHONPATH': '/workspace/backend:/workspace', 'PYTHONDONTWRITEBYTECODE': '1', 'HOME': '/tmp'}
        mounts = [(self.snapshot, '/workspace', 'ro'), (deps, '/deps', 'ro'),
                  (self.run / 'runtime', '/isolated/runtime', 'rw'), (self.run / 'logs', '/isolated/logs', 'rw'),
                  (self.run / 'artifacts', '/results', 'rw')]
        def backend_check(name, command, required=False, *, persistent=False, classification='db-free', extra_env=None):
            # Pytest creates basetemp itself, but requires its parent to exist.
            if command[:2] == ['-m', 'pytest']:
                (self.run / 'artifacts' / name).mkdir()
            return self.check(name, self.container(name, images['backend'], ['/deps/.venv/bin/python', *command],
                mounts=mounts, env=(persistence_env if persistent else env) | (extra_env or {}),
                network=namespace if persistent else 'none', work='/workspace/backend'),
                required, classification=classification)
        backend_check('isolation-db-free', ['/workspace/scripts/validation/preflight.py'], True)
        if self.args.mode == 'focused':
            units = [target for path, targets in self.args.targets.items()
                     if path not in PERSISTENCE_TESTS and path not in DIAGNOSTIC_TESTS for target in targets]
            if units:
                backend_check('focused-unit-tests', pytest_arguments('focused-unit-tests',
                    ['/workspace/' + target for target in units]))
            if not persistence_checks(self.args):
                return
        else:
            self.db_free_checks(backend_check, images, jsdeps)
        if self.args.mode == 'db-free':
            for name in ('migration-up', 'migration-current', 'migration-check', 'persistence-tests', 'schema-checks', 'diagnostics', 'database-restore'):
                self.skip(name, 'db-free mode prohibits services, migrations and schema-dependent execution')
            return
        suites = persistence_checks(self.args)
        if self.args.mode == 'full':
            manifest = json.loads((self.run / 'manifest.json').read_text())
            suites = prioritize(suites, manifest.get('changed_paths', []), *recent_suites(ROOT, self.run.parent, self.run))
        if len(suites) > 999:
            raise ValueError('The bounded full harness supports at most 999 isolated pytest suites')
        for folder in ('postgres', 'redis'):
            (self.run / folder).mkdir()
            self.own_disposable(self.run / folder)
        self.check('postgres-start', self.container('postgres', images['postgres'], ['docker-entrypoint.sh', 'postgres'],
            mounts=[(self.run / 'postgres', '/var/lib/postgresql/data', 'rw')],
            env={'POSTGRES_USER': 'validation', 'POSTGRES_PASSWORD': 'synthetic-validation-only', 'POSTGRES_DB': database},
            detached=True), True, classification='persistence-setup')
        namespace = 'container:' + self.prefix + '-postgres'
        self.check('redis-start', self.container('redis', images['redis'],
            ['redis-server', '--save', '', '--appendonly', 'no', '--databases', str(len(suites) + 1)],
            mounts=[(self.run / 'redis', '/data', 'rw')], network=namespace, detached=True), True, classification='persistence-setup')
        persistence_env = env | {'IACS_VALIDATION_MODE': 'persistence',
            'IACS_DATABASE_URL': env['IACS_DATABASE_URL'].replace(':1/', ':5432/'),
            'IACS_REDIS_URL': 'redis://127.0.0.1:6379/0'}
        backend_check('isolation-persistence', ['/workspace/scripts/validation/preflight.py'], True, persistent=True, classification='persistence-setup')
        self.check('isolation-inspect', ['docker', 'inspect', self.prefix + '-postgres', self.prefix + '-redis',
            self.prefix + '-isolation-persistence'], True, classification='persistence-setup')
        migrated = backend_check('migration-up', ['-m', 'alembic', 'upgrade', 'head'], persistent=True, classification='schema') == 0
        backend_check('migration-current', ['-m', 'alembic', 'current'], persistent=True, classification='schema')
        if migrated:
            backend_check('migration-check', ['-m', 'alembic', 'check'], persistent=True, classification='schema')
            if self.args.database_restore:
                from database_restore import run_rehearsal
                # The rehearsal owns its two extra databases, not the migrated template.
                run_rehearsal(self, images, persistence_env, mounts, namespace)
            else:
                self.skip('database-restore', 'Not requested; opt in with --database-restore')
        else:
            for name in ('migration-check', 'persistence-tests', 'diagnostics', 'database-restore'):
                self.skip(name, 'migration-up failed; no schema-dependent tests attempted')
        for index, relative in enumerate(schema_checks(self.args), 1):
            backend_check(f'schema-check-{index}', ['/workspace/' + relative], persistent=True, classification='schema',
                          extra_env={'IACS_SCHEMA_CONTRACT': 'synthetic-only'})
        suite_records = []
        for index, (relative, classification) in enumerate(suites, 1):
            name, suite_database = suite_identity(self.prefix, index)
            targets = self.args.targets.get(relative, [relative])
            suite_records.append({'targets': targets, 'check': name, 'path': relative, 'classification': classification,
                'template_database': database, 'database': suite_database, 'redis_database': index,
                'evidence': f'artifacts/{name}'})
            self.write('persistence-suites.json', suite_records)
            if not migrated:
                self.skip(name, 'migration-up failed; no schema-dependent tests attempted')
                continue

            def database_client(suffix, command):
                return self.check(name + suffix, self.container(name + suffix, images['postgres'],
                    command, env={'PGPASSWORD': 'synthetic-validation-only'}, network=namespace),
                    timeout=180, classification='persistence-setup')

            created = database_client('-create', ['createdb', '-h', '127.0.0.1', '-U', 'validation',
                                                 '--template=' + database, suite_database]) == 0
            if not created:
                self.skip(name, 'disposable suite database could not be created')
                continue
            try:
                backend_check(name, pytest_arguments(name, ['/workspace/' + target for target in targets]),
                    persistent=True, classification=classification, extra_env={
                        'IACS_DATABASE_URL': persistence_env['IACS_DATABASE_URL'].rsplit('/', 1)[0] + '/' + suite_database,
                        'IACS_REDIS_URL': f'redis://127.0.0.1:6379/{index}',
                        'IACS_RECOVERY_PROBES': 'synthetic-only',
                    })
            finally:
                # Never use --force or drop the template. If an unexpected
                # connection prevents cleanup, retain the failure and let the
                # outer owner remove only this run's PostgreSQL container.
                database_client('-drop', ['dropdb', '-h', '127.0.0.1', '-U', 'validation', suite_database])


NODE_LOCK_CHECK = r"""
const fs = require('fs');
const lock = JSON.parse(fs.readFileSync('package-lock.json', 'utf8'));
const differences = [], installed = [];
for (const [location, expected] of Object.entries(lock.packages)) {
  if (!location || !location.startsWith('node_modules/')) continue;
  const manifest = location + '/package.json';
  if (!fs.existsSync(manifest)) {
    if (!expected.optional) differences.push(location + ': missing');
    continue;
  }
  const actual = JSON.parse(fs.readFileSync(manifest, 'utf8'));
  installed.push([location, actual.version]);
  if (actual.version !== expected.version) differences.push(location + ': installed=' + actual.version + ' locked=' + expected.version);
}
console.log(JSON.stringify({node: process.version, platform: process.platform, arch: process.arch, installed, differences}, null, 2));
if (differences.length) process.exit(1);
"""


def run(args):
    required = required_sources(args)
    before = None
    try:
        if args.mode == 'full':
            errors = inventory_errors(ROOT) + classified_modules(ROOT)[1]
            if errors:
                raise ValueError('; '.join(errors))
        paths, inventory = discover_sources(ROOT, required)
        # All explicit execution targets must be source files before any resource is created.
        for relative in required:
            source_file(ROOT, relative)
        evidence = args.evidence_root.expanduser().resolve()
        if evidence.is_relative_to(ROOT.resolve()) or ROOT.resolve().is_relative_to(evidence):
            raise ValueError('Evidence root must be separate from the assessed repository')
        if args.mode != 'snapshot':
            # Probe from the existing source directory: do not create anything
            # under a proposed evidence path until its mounts are checked.
            before = Harness(args, evidence, ROOT).production_state()
            validate_resource_paths(evidence, args.reuse_dependencies, before)
        probe = None if args.mode == 'snapshot' else docker_free_probe(image_references(ROOT)['backend'])
        storage = StorageGuard(evidence, args.reuse_dependencies, vm_probe=probe)
        storage.check(force=True)
        evidence.mkdir(parents=True, exist_ok=True)
        run = Path(tempfile.mkdtemp(prefix='iacs-validation-', dir=evidence))
        snapshot = run / 'source'
        hashes = copy_sources(ROOT, snapshot, paths, required, check_storage=storage.check)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f'Preflight/snapshot refused: {exc}', file=sys.stderr)
        return 2
    harness = Harness(args, run, snapshot)
    harness.storage = storage
    print('Retained results: ' + str(run), flush=True)
    harness.write('manifest.json', {
        'repository': str(ROOT), 'branch': harness.capture('git', '-C', str(ROOT), 'branch', '--show-current'),
        'commit': harness.capture('git', '-C', str(ROOT), 'rev-parse', 'HEAD'),
        'status': harness.capture('git', '-C', str(ROOT), 'status', '--short'),
        'diff_stat': harness.capture('git', '-C', str(ROOT), 'diff', '--stat'),
        'mode': args.mode, 'database_restore': args.database_restore,
        'changed_paths': changed_files(ROOT, inventory['automatic_untracked']),
        'inventory': inventory, 'sha256': hashes,
        'source_fingerprint': source_fingerprint(hashes), 'dependency_manifests': manifest_hashes(snapshot, frontend=args.mode != 'focused'),
        'host_python': sys.version, 'host_platform': platform.platform(), 'argv': sys.argv,
    })
    if args.mode == 'snapshot':
        harness.write('checks.json', {'snapshot': {'status': 'passed', 'classification': 'host-static'},
            'runtime': {'status': 'not_attempted', 'reason': 'snapshot mode does not use Docker, install, import IACS or run tests'}})
        harness.write('results.json', {'snapshot': 0})
        print(f'Snapshot complete: {len(hashes)} files; fingerprint {source_fingerprint(hashes)}', flush=True)
        return 0
    def interrupted(signum, frame):
        raise KeyboardInterrupt
    previous_handler = signal.signal(signal.SIGTERM, interrupted)
    try:
        harness.write('production-before.json', before)
        harness.execute()
    except (Exception, KeyboardInterrupt) as exc:
        harness.results['harness_error'] = f'{type(exc).__name__}: {exc}'
        print(harness.results['harness_error'], flush=True)
    finally:
        # A second interrupt must not interrupt owned-resource cleanup.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        old_int = signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            harness.cleanup()
            changed_sources = changed_snapshot_sources(snapshot, hashes)
            harness.write('source-integrity.json', {'changed_inputs': changed_sources,
                                                   'new_build_artifacts': 'not part of assessed input manifest'})
            harness.results['source_integrity'] = int(bool(changed_sources))
            if before is not None:
                try:
                    after = harness.production_state()
                    harness.write('production-after.json', after)
                    harness.results['production_unchanged'] = before == after
                except (OSError, subprocess.SubprocessError, ValueError) as exc:
                    harness.results['production_unchanged'] = False
                    harness.results['production_comparison_error'] = type(exc).__name__
            else:
                harness.results['production_unchanged'] = False
            harness.write('results.json', harness.results)
        finally:
            signal.signal(signal.SIGTERM, previous_handler)
            signal.signal(signal.SIGINT, old_int)
        print(json.dumps(harness.results, indent=2), flush=True)
        if args.mode == 'focused':
            print('Focused draft only. Full validation remains required before release.', flush=True)
        print('Retained results: ' + str(run), flush=True)
    return 0 if harness.results.get('production_unchanged') and all(
        value == 0 for key, value in harness.results.items() if key != 'production_unchanged') else 1


def main(argv=None):
    args = arguments(argv)
    try:
        with validation_run_lock(args.mode), validation_interrupts():
            return run(args)
    except (ValidationRunBusyError, OSError) as exc:
        print(f'Isolated validation refused: {exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
