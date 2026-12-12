# IACS agent guide

IACS turns LPR observations into access decisions, movement, presence, alerts,
and audited device operations. Current source and tests define behavior.
Read only the guides relevant to the task:

- [Development](docs/development.md): setup, configuration, dependencies, and storage.
- [Architecture](docs/architecture.md): backend/frontend owners and data flow.
- [Integrations and safety](docs/integrations.md): providers, physical effects, and recovery.
- [Validation](docs/validation.md): isolated checks, browser checks, and retained evidence.

## Safety

- Gate commands use `GateCommandCoordinator` in `backend/app/services/gate_commands.py`.
  Garage and access-device commands use `AccessDeviceService` in
  `backend/app/services/access_devices.py`. Never bypass those owners.
- Validate untrusted LPR input before durable effects. An unregistered arrival
  needs a unique eligible visitor pass to authorise automatic access. An ambiguous
  or denied identity must never inherit that authority. Retain suppressions.
- Commit access and movement decisions before hardware. Presence follows verified
  admission. Build Activity from linked durable records. Phone evidence, technical
  receipts, delivery detail and controls are Admin-only. Realtime hints are transient.
- Provider rejection is failure. Accepted-but-unverified or uncertain commands
  remain reconcilable; restart/backfill and historical repair never replay hardware.
- Preserve Admin confirmation and durable audit for hardware, announcements,
  device configuration, maintenance, schedule overrides, notification sends/tests,
  workflow edits, integration tests, and telemetry purge.
- Live hardware commands require a user-requested supervised test and explicit
  local confirmation as described in the integrations guide. Deployment,
  production migrations, and live provider sends/tests require separate authorization.
  Use isolated test support for simulated arrivals. Never expose secrets or raw
  provider payloads. Local camera diagnostics excludes all external analysis.

## Working rules

- Work in the primary checkout on `main` by default. Create a branch or another
  worktree only when the user explicitly requests it.
- Create or test backups and run database restore rehearsals only when the user
  explicitly requests those actions. A request to edit, validate, commit, push,
  deploy or migrate does not implicitly request them. Preserve existing backups
  and recovery evidence; report any resulting validation or recovery limits.
- Complete the requested change, update affected docs, and run relevant checks.
  Resolve routine choices from existing owners; ask when missing intent changes
  scope or requires live access.
- When the user challenges your work, weigh their feedback against the evidence.
  Investigate if unsure. If your conclusion holds, explain why. If you were
  wrong, identify the specific mistake and correct it.
- If your approach blocks progress, change it and continue within scope unless
  the user's instructions, applicable policy, or a genuine technical dependency
  require a pause.
- During longer tasks, aim to give the user a brief progress update about every
  60 seconds. Send it at a natural break after a step, then keep working.
- Local edits, read-only inspection, and isolated validation are authorized
  development work. Application confirmation requirements do not block edits or
  inert fixture tests. Use exact locked dependencies and explicit harness
  download/reuse modes.
- Development and validation must never exhaust host disk or take production
  offline. Follow [disk-space safety](docs/validation.md#disk-space-safety) before
  every snapshot, install, validation/browser run, image build or backup. Respect
  the free-space reserve and task storage budget; do not overlap bulk runs.
  Keep one verified dependency preparation and clean up owned disposable copies
  and stopped synthetic databases after every run, including failed or interrupted
  runs. Preserve source, evidence, production data and required rollback points.
  After a disk incident, bulk validation stays paused until storage safeguards
  are implemented and checked; documentation alone does not lift that pause.
- Preserve unrelated changes. Before editing backend source mounted into a running
  app, report the live-source constraint; do not create isolation automatically or
  change live source as routine development work.
- Locate owners with `rg -l`, then use bounded reads. Read applicable guides once
  unless they change. Default combined tool output to about 2,000 tokens; retain
  verbose validation output in a local log and report status and relevant failures.
- Use `/api/v1`, existing typed clients/contracts, and bind mounts only.
  Default Compose ports: frontend 8089, backend 8088, Postgres 5432, Redis 6379.
- Keep policy and transactions in services and vendor I/O in modules. Do not add
  compatibility shims, runtime schema bootstrap, setting aliases, or provider bypasses.
  Retire callers, registrations, tests, UI, and docs together.

## Maintainability and efficiency

- All agents working on IACS must use this priority order for reliable changes:
  prevent mistakes through clear ownership, strong types and enforced invariants;
  catch regressions with static analysis, meaningful tests and CI; use concise
  written guidance for judgment that cannot be enforced; focus human review on
  architecture, risk and consequential actions. Turn recurring mistakes into
  structural fixes or executable checks. Resolve routine uncertainty with small,
  isolated prototypes and measured evidence. Preserve all safety and approval
  requirements above. See [the rationale](https://x.com/poteto/status/2111133080526495985).
- Follow the [extension rules](docs/architecture.md#extension-rules). Give each
  change a clear owner; keep API adapters and route views thin. Extract coherent
  policy, request lifetimes or rendering responsibilities instead of growing
  central services, views or generic helper collections.
- Keep integration composition inert and dependencies explicit. Use narrow typed
  ports and checked workflow contracts; do not restore business back-imports,
  duck-typed dispatcher hooks or duplicate authorization/command paths.
- Keep collection reads bounded, filtered and ordered on the server. Reuse the
  typed directory client, cursor pages and selected-ID/detail hydration. Never
  fetch every page to recreate an unbounded list or move global search to the client.
- Compact reads must avoid loading photo blobs, not merely omit them from JSON.
  Use indexed exact/latest-row reads and bounded report predecessor state; do not
  add full-history scans, per-row queries or stale authorization caches.
- Preserve cancellation, request/account lifetimes, directory refresh context and
  dirty drafts. Keep feature logic under its feature owner and shared UI independent
  of features. Fresh selected metadata must survive pagination and invalidation.
- Add new contract/owner modules to the applicable checked-body and strict type
  targets in the validation harness. Do not relax lint/type rules or expand the
  architecture baseline to make new violations pass; fix the dependency or owner.
- For changed hot paths, retain before/after evidence using equivalent outputs,
  small and target-scale synthetic data, query plans/row counts and memory/payload
  measurements. Follow [validation](docs/validation.md#maintainability-and-performance-checks);
  synthetic timings are not production guarantees.
- Complete the [change review](docs/development.md#change-review-and-handoff)
  before handoff. Report the exact checkout, branch/HEAD and commit state along
  with checks, limitations and any remaining work.

## Required checks

- Docs only: check links, source paths/commands, and `git diff --check`.
- Frontend changes: `cd frontend && npm run build && npm test` and the applicable
  [browser checks](docs/validation.md#frontend-browser-checks).
- Local edits are drafts by default. For backend, schema or cross-system drafts
  run [focused checks](docs/validation.md#fast-feedback-while-editing) with
  `python3 scripts/validation/validate.py --test FILE[::NODE]` and explicit
  dependency reuse or downloads. Group related targets in one run. Include
  isolated database tests for persistence or migration changes. Report the
  selection, results and gaps. Stop there for a draft, even on a dirty checkout.
  Do not launch full checks or wait for CI just to hand back local edits.
- Before release or deployment, or when full validation is requested, require
  [full validation](docs/validation.md#release-and-ci) of the exact candidate.
  Run `--mode full` with `--reuse-dependencies` or `--allow-downloads` if no
  matching proof exists. For clean committed source a successful
  `python3 scripts/validation/ci_receipt.py verify` and its Project Checks URL
  count. CI still runs the full inventory. Focused checks cannot approve release.
  Add `--database-restore` only when the user explicitly requests a restore rehearsal.
  CI push/PR checks omit rehearsals; a requested manual run must explicitly enable
  its `database_restore` input. Report checks that were not attempted.
- Harness/source selection: also run
  `python3 scripts/validation/test_source_snapshot.py` and
  `python3 scripts/validation/test_harness_configuration.py`.

Use the isolated harness for backend regression. Report failed or unattempted
checks and their limits.
Repeat checks only after relevant changes or to resolve a failure.
