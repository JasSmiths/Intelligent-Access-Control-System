# Development

Use this guide for a new local instance and routine source work. The
[architecture guide](architecture.md) explains ownership;
[integrations and safety](integrations.md) covers provider and hardware effects;
[validation](validation.md) defines the required checks.

## Default working policy

Work in the primary checkout on `main`. Create branches or additional worktrees,
create or test backups, and run database restore rehearsals only when the user
explicitly requests the corresponding action. Editing, validation, commit, push,
deployment and migration requests do not imply those requests. Preserve existing
work, backups and recovery evidence. Report validation and recovery limits when
an opt-in action has not been requested; do not perform it as a prerequisite.

## Report export limits

Preview and PDF activity share a 10,000-row representation limit: selected events,
all-site timeline rows and selected timeline rows count separately. Subjects may
have at most 10,000 vehicle metadata rows for a report. Oversized requests fail
with HTTP 413 and an actionable period/subject message; results are never silently
truncated. PDF image data URLs total at most 25 MiB, with a separate 25 MiB source
read guard and 64 Mi-pixels of source canvas across embedded occurrences.
Multi-frame images and external/non-data profile sources cannot be exported;
upload a supported static raster profile photo. Public preview URLs and stored
photos remain unchanged. Invalid image sources return 400, size limits 413.

Each process admits one export and rejects concurrent requests with 503 and
`Retry-After: 1`. The whole operation has a 120-second deadline (504 on expiry),
with actual cleanup drained before admitting another operation. Final authority
is checked again before the atomic export/audit commit. If commit outcome cannot
be resolved, 503 includes a reconciliation ID; do not blindly retry an unknown
outcome. Accepted commits retain their receipt. See the measured
[runtime resource envelope](validation.md#final-runtime-pdf-capability) when sizing
exports; input caps do not guarantee a fixed memory footprint.

A visitor report attributes a movement to its saved pass ID, reservation or
recorded arrival/departure event. Conflicting links exclude the event from the
selected visit. Older unlinked observations can match by exact plate within
one unambiguous pass window, provided the event does not identify a resident
or registered vehicle. The separate site-wide comparison timeline keeps its
existing scope.

## Start a new local instance

Install Docker with Compose v2. The images supply Python 3.12, PostgreSQL 16 with
pgvector, Redis, and the frontend build tools. For host-side frontend work use
Node.js 22.22.2+ (22.x), 24.15+ (24.x), or 26+ and npm; use host Python 3.12
for the validation entrypoint.
The production build pins Python 3.12.16 and uv 0.13.9. Node 22.23.5
builds the frontend assets, which Nginx 1.30.7 serves.
The backend shared image ancestry installs locked Playwright Chromium and native
libraries, so the non-root runtime can render reports. Check final-image packaging
with the [runtime PDF smoke](validation.md#final-runtime-pdf-capability).
Image definitions and dependency installation are in the
[backend Dockerfile](../backend/Dockerfile) and
[frontend Dockerfile](../frontend/Dockerfile).

From the repository root, for a new instance with no existing configuration:

```sh
cp .env.example .env
mkdir -p data/backend data/postgres data/redis logs/backend logs/frontend
docker compose -f docker-compose.yml up --build
```

Review [`.env.example`](../.env.example) before starting. Keep the explicit
`-f docker-compose.yml`: the ignored `docker-compose.override.yml` selects an
operational image pair and installation-specific mounts, and plain
`docker compose` automatically loads it. The obsolete core-reset preview Compose
file and its stopped installation were retired after programme completion.

The [base Compose file](../docker-compose.yml) defines these addresses:

| Service | Default host address | Container port |
| --- | --- | --- |
| Console and API proxy | `http://localhost:8089` | 80 |
| Backend API | `http://localhost:8088/api/v1` | 8000 |
| PostgreSQL | `127.0.0.1:5432` | 5432 |
| Redis | `127.0.0.1:6379` | 6379 |

Frontend and backend ports are published on all host interfaces. PostgreSQL and
Redis bind to loopback by default. Keep initial setup local; replace development
credentials and review network exposure before using an instance on a shared
network.

Compose uses host bind mounts: database files under `data/postgres`, Redis
persistence under `data/redis`, application files under `data/backend`, and logs
under `logs/`. The backend runs as a non-root user; its data and log directories
must be writable by that user. Preserve these directories when recreating
containers.

Normal startup runs Alembic migrations when `IACS_AUTO_CREATE_SCHEMA=true`, then
seeds missing product settings and access-device configuration. It also starts
background services and configured integrations. `IACS_SEED_DEMO_DATA` is
currently ignored; it does not create a sample installation. See
[database startup](../backend/app/db/bootstrap.py) and
[application lifecycle](../backend/app/main.py).

Open `http://localhost:8089` and complete first-run setup. The
[setup endpoint](../backend/app/api/v1/auth.py) creates an active Admin and locks
initial setup once any user exists. Read-only startup checks are:

```sh
curl -fsS http://localhost:8089/api/v1/health/ready
curl -fsS http://localhost:8089/api/v1/auth/status
```

Anonymous readiness returns only a Boolean and HTTP 200 or 503. Use an
authenticated Admin session for diagnostics at `/api/v1/health`. The backend
also exposes a minimal liveness check at `/health`.

## Local cleanup and retention

A development or validation run must never exhaust host disk or take production
offline. The 14 October 2026 incident accumulated repeated dependency copies,
stopped synthetic databases and Docker build cache. This must not recur. Apply
the [disk-space safety procedure](validation.md#disk-space-safety) before creating
more working data; neither `/private/tmp` nor an evidence directory is an
unlimited storage allowance.

Retain resources according to their purpose:

| Resource | Retention rule |
| --- | --- |
| Dependencies and browsers | One verified preparation per required lock/runtime identity. Keep at most one active disposable copy; remove completed copies before another run. Do not silently substitute incompatible dependencies to save space. |
| Synthetic databases and runtime files | Retain commands, fixtures, results and failure diagnostics, then remove run-owned state after container cleanup and a fresh mount check. A failed test is not a reason to retain an entire database indefinitely. If raw state is needed to diagnose a failure, record its size, owner and bounded retention before another run. |
| Review and validation evidence | Keep the starting source needed for task-only diffs, reviewed/tested source identities, new files, sanitized logs, results and required review artifacts. Evidence retention does not require retaining installed packages, browser downloads or raw database directories. |
| Tooling and test images | Reuse compatible immutable images. Remove superseded task images only after checking exact identities, all tags and running/stopped container references; preserve current production and required rollback images. |
| Other checkouts | Preserve uncommitted work and task ownership. Never delete or reset a checkout merely to recover space; use the supported worktree lifecycle after its owner releases it. |

Keep `docker-compose.yml` as the portable development definition and the ignored
`docker-compose.override.yml` as the private operational image/storage receipt.
Keep active `data/backend`, `data/postgres`, `data/redis`, logs and authentication
secrets in place. Retain the latest deployment recovery checkpoint under
`data/checkpoints` and the validation evidence supporting release approval.
Delete older backup and preview trees only after their retention is explicitly
authorized and no container mount uses them. Do not recreate a retired preview
from historical receipts without a separately authorized deployment.

When the user requests a backup, inventory existing checkpoints before making
another full backup. Reuse an existing image archive when its verified image
identities satisfy the new
checkpoint, recording the shared archive reference and checksum. Database and
application-data backups represent separate recovery points even when their sizes
match. Consolidate duplicate archives only when rollback instructions remain
usable; do not remove a complete checkpoint on the strength of an image match.
Never place credentials or production backups in portable review bundles.

Docker's unused volumes can still hold recovery databases. Inspect references
from stopped containers as well as running ones, retain named/nonempty volumes
for individual review, and avoid a blanket volume prune. Historical temporary
containers can leave anonymous volumes behind even when test data used bind
mounts. The validation harness removes its owned containers with `docker rm -f -v`
so their anonymous volumes are removed too; it does not prune existing or
unidentified volumes.

The maintained application lives in `backend` and `frontend`, with regression,
architecture and performance tooling under `scripts`. Keep migrations and their
historical schema fixtures: they are required to validate upgrades and recovery.

Generated build output and Python/type-check caches can be removed when no local
process uses them. The obsolete root virtual environment and broken backend
virtual environment were removed during cleanup. Usable development dependencies
belong under `backend/.venv` and `frontend/node_modules`; restore them using the exact
locked installation commands under [Work on source and dependencies](#work-on-source-and-dependencies).
Historical browser outputs removed from the
checkout are retained outside the repository at
`/Users/jas/.codex/backups/iacs/folder-cleanup-20261012/historical-browser-results`;
future browser runs write fresh outputs to `frontend/test-results`.

## Work on source and dependencies

The development definition mounts `backend/app/` read-only at `/app/app`,
`data/backend/` at `/app/data`, `logs/` at `/workspace/logs` and `logs/backend/`
at `/app/logs`. The rest of the checkout stays outside the container. Check
actual mounts before editing. A development source mount exposes changes
immediately to new imports even though Uvicorn has no automatic reload. Dependencies and migrations are baked into the backend
image and require a rebuild when changed. Frontend assets are baked into its
Nginx image, so rebuild the frontend image to show UI edits in Compose.

For frontend hot reload against the local backend:

```sh
cd frontend
npm ci
npm run dev
```

Vite serves port 5173 and proxies API requests and WebSockets to backend port
8088, as defined in [Vite configuration](../frontend/vite.config.ts). Application
clients use relative `/api/v1` URLs and the existing
[typed API modules](../frontend/src/api/).

Integration editor changes belong to the complete keyed provider owner under
[features/integrations](../frontend/src/features/integrations/), with draft/busy
protection supplied by the shared dialog frame. Classify each catalog entry as
managed or scalar and keep managed component coverage exact. A new access-device
provider extends the ordered [binding descriptors](../frontend/src/features/settings/accessDeviceProviders.ts)
and its checked backend policy/adapter contract; do not add provider branches to
the shared editor. Run the inert third-descriptor, confirmation/account lifetime
and affected browser fixtures described in [validation](validation.md).


Install the exact reviewed dependency sets: Python packages come from
[`uv.lock`](../backend/uv.lock), and frontend packages from
[`package-lock.json`](../frontend/package-lock.json). The backend image pins uv
and uses `uv sync --locked`; host-side Python tooling should use the same pinned
uv version from its Dockerfile and `uv sync --locked --extra dev` from `backend/`.
The application does not update dependencies or install runtime package overlays.
Dependency changes belong in reviewed manifests and locks. The
[Project Checks workflow](../.github/workflows/project-checks.yml) audits the
complete locked Python set, including development dependencies, and the frontend
lock, and builds both images.

The backend lock includes `multidict` 7.1.0, which fixes the C-extension
reference leak in [GHSA-54p9-h82j-f925](https://github.com/aio-libs/multidict/security/advisories/GHSA-54p9-h82j-f925).
The frontend lock includes `source-map-js` 1.2.2, which rejects malformed or
oversized indexed source-map offsets ([GHSA-68fv-2mgg-jv7q](https://github.com/advisories/GHSA-68fv-2mgg-jv7q)).
Preserve these fixes when refreshing the dependency locks.

Certifi is constrained to 2026.10.19 or later to remove the compromised emSign
trust root ([GHSA-6q48-6c7w-9gw2](https://github.com/advisories/GHSA-6q48-6c7w-9gw2)).
Rebuild backend images after updating this lock so the installed CA bundle changes.
Pillow is constrained to 13.0.0 or later for its image-decoder and encoder security
fixes ([13.0.0 release notes](https://pillow.readthedocs.io/en/stable/releasenotes/13.0.0.html)).
Profile photos, report images and snapshots retain their existing conversion and
size limits; the dependency upgrade does not change those policies.

The October 2026 refresh updates application and development dependencies,
including Mako 1.4.3 (the Windows
`TemplateLookup` traversal fix is in 1.4.2,
[GHSA-5639-2j2p-m4mx](https://github.com/sqlalchemy/mako/security/advisories/GHSA-5639-2j2p-m4mx)).
Apprise 2 returns a result object; the notification adapter accepts only a
successful result and retains failure handling for partial delivery, no matching
services and timeouts. ESPHome resolves to 46.30.1 on the container platform;
the lock retains 45.6.2 on Intel macOS because newer ESPHome releases cap
`cryptography` below the reviewed application version on that platform.
Python Playwright 1.65.2 renders report PDFs with its bundled Chromium.
JavaScript Playwright 1.65.1 uses its own matching Chromium and WebKit for browser tests.
The UniFi integration uses `uiprotect==25.8.3`, Pydantic 2.14.4 and
platformdirs 4.14.7. The adapter reads the public camera
capabilities and retains the private fields used by zone matching and LPR evidence.
See the
[SDK integration contract](integrations.md#unifi-protect-sdk-contract).

The [automation scheduler](../backend/app/services/automation_scheduling.py)
uses croniter 7. Stored stepped expressions retain their cadence, including
`59/15` for every quarter hour. Impossible dates and expired year fields
produce no next run. Review stored randomized fields before rollout. A random
range outside its field, or a random step wider than its range, now stays
dormant. An administrator can replace it with explicit intended times.
Croniter corrected an hourly scheduling edge in
half-hour daylight-saving gaps. For example, a Lord Howe Island spring
transition skips the nonexistent 02:00 slot and resumes at 03:00. See the
[upstream changes](https://github.com/pallets-eco/croniter/blob/7.0.0/CHANGELOG.rst).

SQLAlchemy stays on the patched 2.0 line (`>=2.0.58,<2.1`). Review transaction
and fixture ownership separately before changing this dependency bound; retain
the supported recovery expiry and rollback assertions.

Use the [isolated validation harness](validation.md#fast-feedback-while-editing)
for local backend drafts. Select the tests that exercise the change. Reserve
[full validation](validation.md#release-and-ci) for release, CI or an explicit
request. Add `--database-restore` only when the user requests a restore rehearsal.
If backend source is mounted into a running installation, report that constraint
before editing it; do not create a branch or worktree automatically. Existing
installation startup, deployment, production migration, provider sends, and hardware tests require
separate authorization.

## Change review and handoff

Before editing, record the checkout path, branch/HEAD and existing changes. Work
on `main` in the primary checkout by default. Create a branch or worktree only
when explicitly requested; identify any requested isolated or detached work at
handoff. Preserve the original working state and separate pre-existing
changes from the implementation diff. Do not claim work is committed, merged or
deployed when it is only present as local edits.

Before implementation, identify the domain owner, callers and contracts using
[architecture](architecture.md#extension-rules). State the behavior being preserved
and, for a hot path, how read/query count, retained history and payload size scale.
Extend an existing owner when its responsibility fits; a new feature should not
require copying policy into routes, the shell, vendor modules or multiple facades.

Treat an ordinary edit as a local draft. Hand it back with the affected tests,
their results and any coverage still outstanding. A draft can be uncommitted.
Committing or pushing alone does not require a second local run or waiting on CI.
Before release or deployment, report full results for the exact candidate or the
[verified CI run](validation.md#count-an-existing-ci-result) for clean committed
source. Keep deployment authorization separate.

Before handing off a change, review the complete implementation against these
requirements and fix concrete issues found:

1. Policy, transactions, authorization, hardware and durable handoffs have the
   existing owners; composition is inert and dependencies remain explicit.
2. Modules have cohesive responsibilities and typed contracts. New owners are
   included in the applicable harness type targets. No new cycle, compatibility
   shim, blanket lint suppression or weakened architecture baseline is introduced.
3. Collection/history reads and payloads have explicit bounds; media and related
   records do not hide unbounded reads, lazy loads or per-row queries. Relevant
   performance evidence preserves equivalent results and states its limits.
4. Frontend selection, invalidation, cancellation, permissions and dirty drafts
   remain correct, including selected records outside the current page. Feature
   mutation/retry refreshes await their own read owners; unrelated operational
   failures must not relabel an accepted save or deletion as a failed mutation.
5. Callers, tests, registrations, migrations and affected guides change together.
   Run the [required checks](validation.md#choose-the-checks); fix failures and
   rerun checks affected by the repair. DB-free checks do not establish persistence
   or recovery behavior: run relevant isolated database checks without backup or
   restore steps, and report any coverage left unattempted. Restore rehearsals
   require the user's explicit request.

Handoff includes a plain-English result, the exact worktree and branch/HEAD,
commit state, checks and retained evidence, unresolved limitations and deployment
status. Explain measured performance using the tested dataset and operation; do
not turn a synthetic substep benchmark into an end-to-end latency claim.
Also report starting/final free space, peak task storage when measured, retained
dependency/image identities, disposable cleanup results and any remaining storage
owner or retention decision. A release handoff must not leave unbounded temporary
data behind.

## Configuration, authentication, and proxying

[`core/config.py`](../backend/app/core/config.py) owns `IACS_` bootstrap
configuration: database and Redis connections, paths, environment, CORS, trusted
hosts, public URL, and schema/recovery posture. Compose reads `.env` and supplies
the backend environment. Product settings, such as timezone, auth cookie options,
LPR tuning, and provider credentials, are managed through the console and stored
in the database by [the settings service](../backend/app/services/settings.py).
Environment defaults seed missing settings; they do not overwrite existing
database settings on each restart.

On first development startup, [auth secret loading](../backend/app/core/auth_secret.py)
generates `data/backend/auth-secret.key`. This root secret signs sessions and
protects stored secrets through [Fernet encryption](../backend/app/core/crypto.py).
Back it up with the database and application files, and keep it out of Git.
Use Settings → Auth & Security for supported file-backed rotation. The advanced
`IACS_AUTH_SECRET_KEY` override disables UI rotation. Outside development/test
environments, startup requires an existing non-placeholder secret file or
environment override and rejects the default PostgreSQL password.

For a reverse proxy, target the frontend port 8089 and enable WebSocket upgrades.
[Nginx](../frontend/nginx.conf) forwards `/api/` and WebSockets to the backend;
port 8088 remains available for direct API debugging. Set `IACS_PUBLIC_BASE_URL`
to the externally reachable URL, restrict `IACS_TRUSTED_HOSTS`, and configure
`IACS_CORS_ORIGINS` for the browser origins in use. With HTTPS, enable the secure
auth cookie in Auth & Security. `IACS_ROOT_PATH` declares a backend proxy subpath;
the supplied frontend configuration assumes hosting at `/`, so a subpath also
needs an explicitly matched proxy/frontend configuration.

## Schema upgrades, backup, and recovery

The Compose image pairs PostgreSQL 16.16 with pgvector 0.8.7. Historical
migrations use the extension. The assistant retirement migration drops the old
HNSW tables and the extension, so a database at the current schema head needs
no vector extension update. [Retirement migration](../backend/alembic/versions/20261005_0010_retire_assistant_messaging.py)

The [history search migration](../backend/alembic/versions/20261212_0028_history_search.py)
requires PostgreSQL's `pg_trgm` extension. The server must offer it and the
migration role must be able to enable it if missing. Allow for two GIN index
builds, including their disk use and write locks, when scheduling the upgrade.
The [chart retirement](../backend/alembic/versions/20261212_0025_retire_top_charts.py)
removes obsolete chart state and retires unsent chart notices. Historical
rule definitions, audit evidence and completed deliveries remain.

When upgrading straight through revision 0027, PostgreSQL needs to commit the
new operational alert type before it can be used. The upgrade commits through
0028 and checks that type before changing camera settings. Run
`alembic upgrade head` in one invocation so 0029 and 0030 commit together. If
adding the alerts fails, the database stays at 0028 with the original settings intact.

[Camera retirement](../backend/alembic/versions/20261212_0029_retire_manual_analysis.py)
removes the old provider selector, unused settings and two retired credential
types. Deleting local credentials cannot revoke keys held by external providers.
Only a previously active OpenAI selection with explicit consent and a configured
key can stay active. Local remains Local. Removed values cannot be reconstructed
by downgrading the schema.

[Notification review](../backend/alembic/versions/20261212_0030_notification_reviews.py)
adds missing operational alerts for current-format uncertain deliveries.
Before the separately authorised production upgrade, check the candidate
identities read-only against existing open and resolved incidents. This site's
audit identified two missing November cases and 54 older July receipts without
a recovery version. Reconcile any difference before applying the migration.
Existing reviews, legacy history and original deliveries are preserved. This
step queues no work, sends no messages and makes no device calls.

The [Activity search migration](../backend/alembic/versions/20261220_0031_activity_search.py)
uses the existing `pg_trgm` extension. Allow disk space and a maintenance
window for two GIN index builds on `access_events`. One covers normalised
plates and sources. The other covers only recorded visitor names. These builds
block writes to the table until the migration commits.

For an existing PostgreSQL 16 installation, review its indexes before rollout.
The release recommends rebuilding B-tree indexes on `bpchar`, GiST indexes
using `gist_trgm_ops`, and GIN indexes when corruption is suspected. IACS
uses GIN for workflow keys and history search. Check site-specific
indexes and extensions against the release notes when planning maintenance.
[PostgreSQL 16.16 migration notes](https://www.postgresql.org/docs/release/16.16/)

The Redis service uses 7.4.12 in standalone mode with append-only persistence.
[Redis release notes](https://github.com/redis/redis/releases/tag/7.4.12)

Use [Alembic migrations](../backend/alembic/versions/) for schema changes.
`IACS_AUTO_CREATE_SCHEMA` controls `alembic upgrade head` at startup; it is not an
ORM table bootstrap. For a managed deployment, disable automatic migration and
apply an explicitly authorized migration using the matching backend artifact.
Stop old workers before upgrading and retain matching source and backend/frontend
images. The resident recovery migration preserves existing notifications as immediately
eligible and leaves expiry notices disabled for existing residents. Its downgrade
guard protects scheduled delivery deadlines and saved recipient settings. Create or test a backup only when explicitly requested. A requested backup
should cover PostgreSQL, application files and the auth secret as appropriate.
Before an authorized destructive change, state the available recovery point and
any recovery limit; do not create or test a backup automatically.

Read the touched migrations' upgrade and downgrade behavior. The
[updater retirement](../backend/alembic/versions/20260920_0008_remove_dependency_updaters.py)
drops data and only recreates empty structures on downgrade. The
[assistant/messaging retirement](../backend/alembic/versions/20261005_0010_retire_assistant_messaging.py)
refuses downgrade and requires a matching database/file backup and image pair.
Changing images alone cannot recover retired data. Retained files from retired
features are not permission to delete them during an upgrade.

[`IACS_RECOVERY_HOLD`](../backend/app/recovery_hold.py) starts a compatible image
without migration or background executors, checks that the retained database
revision matches that image's Alembic head, and permits authentication plus a
bounded set of recovery reads. It rejects mutations and WebSockets and reports
readiness as 503. Before reactivation, reconcile external effects accepted after
the restored backup: those receipts may be missing from the restored database.
When explicitly requested, the harness's synthetic restore rehearsal validates
its fixtures, not an installation's real backup or permission to resume delivery.

## Directory read contracts

People and vehicle list endpoints under `/api/v1` return
`{items, total, next_cursor}`. The default page has 50 items; `limit` must be
between 1 and 200. Search uses `q`, active-state filtering uses `active`, and
people may be filtered by `group_id`. Cursors belong to the same filters and
ordering; discard them when a filter changes. Ordering includes the record ID
to handle equal display names or registrations.

Use `GET /people/{id}` and `GET /vehicles/{id}` for detail. Explicit `ids`
lookups and vehicle `registrations` lookups are bounded to 200 values per request.
Use the typed directory client for URL encoding, pagination and selected-record
hydration. Repository callers have migrated together; the old array response is
retired. External consumers must adopt the page contract before deployment.

The normalized active-plate index is migration `20261006_0011`. It adds no
columns or data transformations, and its downgrade removes only that index.
Production migration and deployment remain separately authorized operations.

Vehicle information uses additive migration `20261007_0012`: nullable summary
provenance fields, separate per-vehicle snapshots and leased arrival jobs. It does
not backfill or contact providers. Downgrade refuses populated snapshots/jobs;
use a matching backup/source restore instead of deleting durable work. DVSA is
disabled by default. Configure it only through the existing confirmed settings
workflow; local credential files are not runtime dependencies. Public contracts
and cache/recovery behaviour are documented in [integrations](integrations.md#vehicle-information-and-mot-history).

Durable access work uses migration `20261007_0013`. Its downgrade refuses
populated intake, window, completion, publication or HA state; it does not
turn durable work back into the retired RAM pipeline. Recover with a verified
matching source/image/schema and database/file backup, or a compatible fix-forward
image. An old image alone cannot process this state safely. Inspect uncertain
physical receipts and outstanding original-authority work under recovery hold
before enabling workers; a restore cannot undo effects that happened after backup.
