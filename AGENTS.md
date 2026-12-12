# IACS agent guide

## Default for GPT-6.3 Astra and all coding agents

Deliver the smallest complete change that solves the user's problem. Current
source and tests define behavior. Apply these defaults without prompting.

- Trace a representative case and its failure path. Remove unnecessary work
  first. Extend the existing owner. Add abstractions, settings, dependencies,
  storage or jobs only when a concrete requirement needs them.
- Give each decision one owner. Build Activity from linked
  records. Keep optional reporting and diagnostics off the arrival path.
  Preserve ordering, deadlines, durable handoffs and recovery.
- Review the whole diff for fewer decisions, copies of state or operations per
  request. Moving code alone doesn't count. Retire superseded callers,
  registrations, UI, tests and docs together. Flag unrelated issues separately.
- Prevent recurring mistakes with types and enforced invariants, then tests,
  static checks and CI. Use small isolated experiments to resolve uncertainty.
  Reserve human judgment for consequential decisions.

## Safety and live operations

- Validate LPR input before durable effects. Retain suppressions. Automatic
  access for an unregistered arrival requires a unique eligible
  [visitor pass](docs/integrations.md#visitor-admission). Ambiguous or denied
  identities cannot use one.
- Commit access and movement decisions before hardware. Recheck authority at
  dispatch. Use only [GateCommandCoordinator](backend/app/services/gate_commands.py)
  for gates and [AccessDeviceService](backend/app/services/access_devices.py)
  for garage and device commands. Verify admission before marking an arrival
  present or opening garages automatically.
- Rejection is failure. Keep uncertain or unverified outcomes reconcilable.
  Never replay hardware during restart, backfill or historical repair.
- Keep technical evidence, phone data, delivery details and controls Admin-only.
  Realtime hints are transient. Local mode blocks external camera analysis.
  [Automatic OpenAI checks](docs/integrations.md#camera-privacy) require explicit
  Admin opt-in. Never print secrets or raw provider payloads. Select only
  non-sensitive fields when inspecting configuration.
- Preserve [Admin confirmation and durable audit](docs/integrations.md#commands-confirmation-and-evidence)
  for all listed actions, including one-off integration tests. Deployment, production
  migrations and live provider sends/tests each need separate authorization.
  Live hardware commands require a user-requested [supervised test](docs/integrations.md#supervised-live-testing)
  and explicit local confirmation. Simulate arrivals only in isolation.
- Create or test backups and rehearse restores only on explicit request.
  Preserve backups and recovery evidence. Report any resulting coverage limits.

## Working in this checkout

- Use the primary checkout on `main`. Branch or create a worktree only on
  explicit request. Preserve unrelated changes. Local edits, read-only
  inspection and isolated tests are authorized. Report live backend source
  mounts before editing. Never change live source or create isolation by default.
- Check [Compose setup](docs/development.md#start-a-new-local-instance) before
  running services. Plain Compose can load operational overrides. Use bind mounts only.
- Locate owners with `rg -l`. Read relevant guides once, bound output to about
  2,000 tokens and log verbose checks locally. Resolve routine choices from
  evidence. Ask about scope or live access when needed. Update the user about
  once a minute during longer tasks.
- Apply [extension rules](docs/architecture.md#extension-rules). Keep policy
  and transactions in services, vendor I/O in modules, composition inert and
  adapters thin. Reuse typed `/api/v1` contracts. No compatibility shims,
  runtime schema bootstrap, setting aliases or provider bypasses.
- Bound reads and search on the server. Avoid per-row queries, full-history
  scans, photo blobs in compact reads and stale authorization caches. Preserve
  selected records, refresh context, cancellation, account boundaries and drafts.
- Check new owners against the [type policy](scripts/validation/type_targets.py).
  Verify inherited coverage. Never weaken lint, types or architecture checks.
  For hot paths retain [before/after evidence](docs/validation.md#maintainability-and-performance-checks)
  on equivalent outputs at small and target scale, including queries, rows,
  memory and payloads. Synthetic timings cannot establish production latency.

## Validation and handoff

- Apply [disk safeguards](docs/validation.md#disk-space-safety) before snapshots,
  installs, checks, browser runs, builds or backups. Respect reserve and budget.
  Never overlap bulk runs. Reuse one verified preparation. Clean up owned
  disposable data and synthetic databases even after failure or interruption.
  After disk exhaustion, pause bulk work until safeguards are implemented and tested.
- Follow [required checks by change](docs/validation.md#choose-the-checks),
  including browser and harness checks where applicable. For docs-only edits, check
  links, paths and commands and run `git diff --check`.
- Local edits are drafts. Use the [isolated harness](docs/validation.md#fast-feedback-while-editing)
  with locked dependencies and explicit reuse or downloads. Group focused
  backend tests. Include database tests for persistence or migrations.
  Skip full runs and CI waits for draft handoff. Repeat checks only for
  relevant changes or failures.
- Release, deployment or requested full validation requires [full proof](docs/validation.md#release-and-ci)
  for the exact candidate. A [verified CI receipt](docs/validation.md#count-an-existing-ci-result)
  with its run URL counts for clean committed source. Restore rehearsals remain
  separate opt-ins.
- Complete the [change review](docs/development.md#change-review-and-handoff).
  Explain results, removals and trade-offs in plain English. Report checkout,
  branch, HEAD, commit and deployment status, tests, gaps and remaining work.
