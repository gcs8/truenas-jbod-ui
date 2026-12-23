# Contributing / Agent Rails

This file is the shared contributor and agent rails document for
`gcs8/truenas-jbod-ui`.

The project is an off-box Docker UI for physical enclosure, disk, history,
Storage Fabric, and maintenance visibility across validated TrueNAS CORE/SCALE,
Quantastor, generic Linux, ESXi, BMC/IPMI, and appliance paths. It is an
operator tool first. Keep changes anchored to correctness, supportability,
source-labeled evidence, and safe local operations.

## Startup Workflow

At the start of a work session:

1. Start from the actual repository root. If the repo path is not explicit,
   discover it before reading or editing files.
2. Read `AGENTS.md`, then this file. `HANDOFF.md`, `TODO.md`, and `PLANS.md`
   are maintainer-local worktree files that are not tracked here. Read them only
   when the current worktree provides them; do not search for or create them.
3. Treat the GitHub issue tracker as the public open-item queue and the active
   issue or PR thread as the source of truth for its scope. A maintainer-provided
   local handoff may add private operational context but does not replace live
   repository and GitHub state.
4. Do not revisit older decisions unless the user or current issue/PR thread
   says to do so.
5. Before editing, state the intended scope, likely files, risk tier, and
   validation tier.
6. Keep work in small bounded chunks. Finish or explicitly defer one chunk
   before starting another.
7. Record material progress in the working issue or PR thread:
   - what changed
   - what was verified
   - what remains open
   - what was intentionally deferred, with a tracked follow-up issue rather
     than only a closure comment

Read `docs/DESIGN_RULES.md` for how the app is meant to behave before you write
code, a review or an issue.

For release or release-adjacent work, review `docs/RELEASE_CHECKLIST.md` before
changes. Older cycle plans and release records under `docs/archive/` are
historical records, not active scope.

## Standing Maintenance Priorities

These priorities originated during the v0.21 confidence pitstop and remain the
default posture for maintenance work. Current release state lives in
`docs/ROADMAP.md` and `CHANGELOG.md`.

Prioritize work that improves operator confidence and future change safety:

- reduce Storage Fabric complexity without changing the operator contract
- improve tests, fixtures, test speed, and failure messages
- isolate platform-specific collection, parsing, and fabric-building seams
- make safe local validation obvious for humans and agents
- tighten release automation around the validation matrix
- harden backup import path validation
- harden embedded JSON/script escaping
- harden admin sidecar guardrails for the intended LAN/headless model

The operator contract must remain stable:

- slot identity remains trustworthy
- LED identify remains explicit and capability-gated
- physical-disk situational awareness remains primary
- live enclosures, saved chassis views, and virtual storage views remain aligned
  peer concepts
- platform visibility stays honest and source-labeled across CORE, SCALE,
  Quantastor, Linux, ESXi, and BMC/IPMI paths
- functional parity means a predictable operator experience, not identical
  feature sets on every platform
- the UI is a desktop operator application; mobile and tablet layouts are
  unsupported and incidental rendering must not be documented or tested as a
  product capability

## Standing Non-Goals For Maintenance Cycles

Do not pull broad feature work into a maintenance cycle unless it fixes a live
regression or prevents operators from misreading existing data.

Defer these unless explicitly approved for the current cycle:

- deeper Linux sysfs/SAS/NVMe enrichment
- new Quantastor HA model changes
- ESXi RAID-management actions
- BMC write controls beyond existing identify/locator boundaries
- major visual redesign unless needed to fix a regression
- app-dev busywork that does not improve operator correctness or supportability
- large rewrites of Storage Fabric, inventory, or browser UI without a staged
  migration plan and tests

## Safety And Data Boundaries

Do not copy, paste, summarize, or store secret-bearing or local-only content in
prompts, notes, handoffs, tickets, test fixtures, or docs unless the user
explicitly approves the exact source and purpose.

Avoid copying or dumping:

- `.env`
- `config.yaml`
- SSH keys or known-hosts material
- `secrets.env`
- `.git` internals or repository metadata dumps
- logs
- history databases
- `data/`
- `node_modules/`
- caches
- generated public-demo artifacts
- unrelated shares or mounted data

Normal Git commands are allowed and expected. Use `git status`, `git diff`,
`git log`, and similar commands to understand work state, but do not paste raw
`.git` internals or broad repository metadata dumps into external notes.

Safe sources include:

- source files
- tests
- docs
- workflows
- `.env.example`
- `config/config.example.yaml`
- checked-in fixtures that are not generated or secret-bearing
- non-secret Docker runtime shape

When inspecting a live Docker stack, keep output at a non-secret shape level:

- container names
- images
- ports
- mount paths without file contents
- health state
- log shape without secret-bearing lines
- non-secret environment key names only

Do not crawl unrelated shares, home directories, backups, or mounted data unless
the user explicitly approves that scope.

## Admin Sidecar Framing

The admin sidecar is a supported local-ops control plane for setup,
backup/restore, runtime control, profile editing, and maintenance.

Important framing:

- It is intended for LAN/headless/local infrastructure use, not public Internet
  exposure.
- It is optional and explicitly started.
- It keeps running by default. `ADMIN_AUTO_STOP_SECONDS` is `0` in the app, the
  Compose files and `.env.example`. A positive number, for example `3600`, turns
  on a timer that stops it that many seconds after it starts.
- It has no login by default, so anyone who can reach its port can use it while
  it runs. The timer and Basic sign-in are opt-in.
- It is powerful because it can touch config, runtime state, backups, and Docker
  control paths.

Do not describe the intended LAN/headless model as inherently wrong. Do keep the
operator guardrails clear: explicit start, restricted port, no public-facing
assumptions, cautious backup/import handling, and careful treatment of secrets.

## Validation Tiers

Pick the lightest tier that proves the change, then escalate when risk or scope
requires it. Record exact commands and results in the working issue/PR or, for a
release, its release wrap.

### Tier 0: Read-Only Orientation

Use this before planning, scouting, or reviewing.

Allowed:

- read safe docs, source, and tests
- inspect file names and repo structure
- inspect GitHub workflow definitions
- inspect non-secret Docker runtime shape if a stack is already running

Do not:

- edit files
- install dependencies
- start or stop containers
- read secret/local-only files
- rely on hidden local history/data as universal truth
- claim validation passed just because code was inspected

Useful orientation files:

- `README.md`
- `package.json`
- `docker-compose.yml`
- `docker-compose.dev.yml`
- `.github/workflows/`
- `CHANGELOG.md`
- `docs/ROADMAP.md`
- `docs/RELEASE_CHECKLIST.md`
- `docs/JBOD_RUNNER_TRIAL.md` for the manual native runner trial boundary
- `docs/SCREENSHOT_CAPTURE.md` when recapturing public-demo screenshots
- `docs/PUBLISHING_THE_WIKI.md` for how the wiki source is verified and
  published
- `docs/SAS_DIAGNOSTIC_DECODER_SOURCES.md` when working on the SAS Fabric
  decoders
- relevant tests under `tests/` and `qa/`

### Tier 1: Safe Source Checks

Use for docs, source-only changes, parser work, tests, and JavaScript syntax
safety.

The authoritative Tier 1 source-validation entrypoint is the platform-aware
wrapper. Run it from the repository root:

```bash
python scripts/dev_check.py --safe
```

It runs the applicable Python suite, compileall, bounded Ruff, every maintained
JavaScript source and `qa/*.spec.js` syntax check, diff hygiene, JavaScript unit
tests, the checked-in performance baseline check, and Prometheus rule validation
when `promtool` is available. The final named summary reports every gate as
`PASS`, `FAIL`, or `SKIP`; a missing `promtool` is an explicit `SKIP` with a
reason rather than silent success.

On POSIX, `--safe` runs full unittest discovery to mirror the source-level CI
test boundary. On Windows, use the project virtualenv interpreter when present:

```powershell
.\.venv\Scripts\python.exe scripts\dev_check.py --safe
```

Windows runs the centrally classified portable Python suite. It explicitly
skips and names suites that transitively import the POSIX-only `fcntl` backup
path or assert POSIX ownership, permission, link, descriptor, or process-ID
semantics. Suites that assert sub-200ms cancellation or transport deadlines are
also excluded because that timing is not reliable under the Windows event loop.
The performance baseline is skipped because its history-store fixture requires
POSIX directory-descriptor inspection. Do not replace that honest result with
full unittest discovery or claim those POSIX contracts were validated on
Windows. Run the POSIX CI/Linux gate for their coverage.

Windows, including running the app under Docker Desktop, is best-effort. CI has
no Windows runner and no native Windows `dev_check.py --safe` run is recorded,
so a Windows failure is a bug to fix. CI catches one kind: it runs the portable
list on Linux with `fcntl` blocked (`python scripts/check_windows_portable_tests.py`),
and both required Python checks fail when a listed module or test needs it.
Import such a module inside the test and skip there without `fcntl`, or put the
test in a module that is not on the list.

Raw command reference (the wrapper remains authoritative):

```bash
python -m unittest discover -s tests -p "test_*.py" -v
COVERAGE_CORE=sysmon coverage run -m unittest discover -s tests -p "test_*.py" -v && coverage report
python scripts/run_test_shard.py discover --output head-ids.json  # every test identity; refuses to overwrite
python scripts/run_test_shard.py discover --root ../base-worktree --output base-ids.json  # a `git worktree` of the base
python scripts/run_test_shard.py compare --base base-ids.json --candidate head-ids.json  # removed or added tests
python scripts/run_test_shard.py run --shard 1 # one CI shard; `list` prints the table
python -m compileall app admin_service history_service scripts tests
node --check app/static/app.js
node --check app/static/sas_fabric_view.js
node --check admin_service/static/admin.js
node --check history_service/static/dashboard.js
for spec in qa/*.spec.js; do node --check "$spec"; done
git diff --check
ruff check app admin_service history_service scripts tests --select E4,E7,E9,F,PGH003,PGH004
npm run test:unit
python scripts/build_perf_baseline.py --check
promtool check rules prometheus/rules/truenas-jbod-ui-alerts-v1.yml
```

The exact source-gate set is shared with CI and declared fail-closed against
`.github/workflows/ci.yml`; the Windows plan keeps the nonportable performance
baseline visible as an explicit skip. `--full` runs the same safe, local,
no-live-data source gates plus the checked-in public-demo artifact check. Set
`PROMTOOL_BINARY` to an installed executable when it is not on `PATH`.

Install dev-only validation tools before running the wrapper or coverage command
in a fresh environment:

```bash
python -m pip install -r requirements-dev.txt
```

Targeted suites by risk area:

```bash
python -m unittest tests.test_sas_fabric tests.test_inventory tests.test_parsers tests.test_platform_parity_fixtures -v
python -m unittest tests.test_admin_service tests.test_account_bootstrap tests.test_system_backup -v
python -m unittest tests.test_history_service tests.test_perf tests.test_perf_harness tests.test_snapshot_export -v
python -m unittest tests.test_release_status tests.test_release_wrap_validator -v
```

#### Source-shape checks

`tests.test_source_shape` holds two lists that only move down:

- `SIZE_CEILINGS`: no `.py`, `.js`, `.css` or `.html` file under `app`,
  `admin_service`, `history_service`, `scripts`, `tests` or `qa` may exceed
  3,000 lines, except the listed files, each held to its own ceiling.
- `CROSS_PACKAGE_IMPORTS`: per pair of packages among `app`, `admin_service`
  and `history_service`, the files that import the other package today.

When a file goes over its limit, move code into a new module. When an import
crosses packages, keep the code inside its own package. Raising a ceiling or
recording a new import is a maintainer decision made in the diff. When the
test says an entry is stale (the file shrank, was removed, or no longer
imports the other package), lower or remove that entry as the message says.

If browser QA dependencies are needed:

```bash
npm ci
npm run qa:ui:install
```

### Tier 2: Docker Dev Feedback

Use when behavior depends on the running app, health endpoints, optional
sidecars, browser flows, runtime settings, or source/container packaging.

Use source-build commands only in a development checkout or an approved dev
runtime workspace:

```bash
cp .env.example .env
cp config/config.example.yaml config/config.yaml
docker compose -f docker-compose.dev.yml up -d --build
```

Do not paste the resulting `.env` or `config/config.yaml` into prompts, notes,
handoffs, issues, or docs.

Default dev ports:

- main UI: `8080`
- history sidecar: `8081`
- admin sidecar: `8082`

Health checks:

```bash
curl -fsS http://localhost:8080/livez
curl -fsS http://localhost:8080/healthz
```

To include optional sidecars, set `COMPOSE_PROFILES` in `.env` (for example,
`COMPOSE_PROFILES=history,admin`), then use the same source-build command:

```bash
docker compose -f docker-compose.dev.yml up -d --build
```

Sidecar matrix to validate when relevant:

1. UI only:
   - history stopped
   - admin stopped
   - `:8080/livez` and `:8080/healthz` healthy
2. UI + history:
   - admin stopped
   - `:8080/livez`, `:8081/livez`, `:8081/healthz`
   - `/api/history/status`
3. UI + admin:
   - history stopped
   - `:8080/livez`, `:8082/livez`, `:8082/healthz`
   - admin runtime cards handle stopped history intentionally
4. UI + history + admin:
   - all HTTP services healthy
   - runtime cards show aligned running versions after startup/restart
5. Scheduler disabled:
   - scheduler is the only running service
   - Unix-socket health and library requests succeed
   - config and full policies stay disabled, with no job or artifact
6. Scheduler enabled:
   - scheduler and admin are the only running services
   - one synthetic config backup completes and verifies
   - restart/readback retains the same catalogued artifact
   - Compose resources and scratch state are removed afterward

Browser smoke:

```bash
npm ci
npm run qa:ui:install
npx playwright test qa/public-demo.spec.js
PLAYWRIGHT_ADMIN_BASE_URL=http://127.0.0.1:8082 npx playwright test qa/admin-operations.spec.js
```

CI runs the fixture-only browser specs on every pull request:
`qa/admin-draft-target-ownership.spec.js`, `qa/chassis-row-overflow.spec.js`,
`qa/connections-clear-selection.spec.js`, `qa/connections-overflow.spec.js`,
`qa/header-and-disk-path-layout.spec.js`, `qa/heatmap-temperature-bands.spec.js`,
`qa/offline-snapshot.spec.js`, `qa/release-contract.spec.js`,
`qa/saved-view-selection.spec.js`, `qa/ui-a11y-narrow-layout.spec.js`,
`qa/ui-coverage.spec.js`, `qa/ui-coverage-primary-crawl.spec.js`,
`qa/ui-scope-safety.spec.js`, and `qa/upgrade-notice.spec.js`. They build their
own synthetic fixtures and need no running stack:

```bash
npx playwright test qa/admin-draft-target-ownership.spec.js qa/chassis-row-overflow.spec.js qa/connections-clear-selection.spec.js qa/connections-overflow.spec.js qa/header-and-disk-path-layout.spec.js qa/heatmap-temperature-bands.spec.js qa/offline-snapshot.spec.js qa/release-contract.spec.js qa/saved-view-selection.spec.js qa/ui-a11y-narrow-layout.spec.js qa/ui-coverage.spec.js qa/ui-coverage-primary-crawl.spec.js qa/ui-scope-safety.spec.js qa/upgrade-notice.spec.js
```

In CI they run as four parallel `Fixture browser specs (leg N)` jobs. Each leg
runs the explicit spec list in its matrix entry in `.github/workflows/ci.yml`,
in the `Run fixture-only browser specs` step, with two Playwright workers; leg 4
also runs the public demo checks and the current-source demo smoke once. The
legs need only the route job, so they start beside the unit shards. The
required `Checked-in public demo artifact` check waits for all four legs and
for the `javascript-source` and `python-source` gates, and fails unless each of
those succeeded. A new fixture spec must be added to exactly
one leg (pick the one with the least measured time); a spec that should not run
there goes in `NOT_ON_A_FIXTURE_LEG` in `tests/test_ci_browser_legs.py` with
the place it runs instead. That test fails on a spec that is on no leg or on
two.

`qa/header-and-disk-path-layout.spec.js` also registers the Storage Fabric
stale-refresh suite from `qa/fixture-suites/`. Its standalone entry point is
`qa/fabric-stale-refresh.spec.js`, so it can run alone locally without changing
CI's workflow list. Run either the combined entry point or the standalone
suite, not both, to avoid duplicate execution.

### UI coverage

Screenshots of default views miss most layout defects: a heading that stacks
one letter per line only in Heat Map mode, a Disk Path label that breaks inside
a word, tile text that is unreadable on one heat colour. The UI coverage
tooling exists to catch those automatically.

- `qa/ui-states.json` is the UI state inventory. Each state names a page, the
  selector steps that reach it, the controls it renders (`covers`) and a safety
  class: `read`, `app-write-revert` (app-local writes such as names, notes,
  display preferences, saved views or page order, with the exact `revert`
  steps and a `verify` re-read), `led` (identify on, then off, verified off) or
  `forbidden` (appliance or array writes beyond the identify LED, bootstrap,
  sudo or account changes, SMART test starts, backup and restore, history purge
  or adopt, configuration saves that reach appliances). Forbidden states are
  listed for completeness and never actuated. A state's `requires` selector
  must be visible for the state to run on a target, and with
  `requires_enabled: true` also enabled; otherwise the state is
  `not-applicable` there before any step runs. A forbidden confirm-preview
  state that clicks its required control must set `requires_enabled`, so a
  page that renders the control disabled (writes or SSH off) is not reported
  as a failed preview, while an enabled control whose preview fails still
  fails the crawl.
- `qa/ui-routes.json` is the reviewed backend route manifest. Every FastAPI
  route of the main UI, history and admin services is listed with a class
  (`read`, `read-post`, `read-heavy`, `appliance-load`, `app-write`, `led`,
  `forbidden`, `internal`; see `qa/ui-crawl/routes.js`), a one-line reason and
  a fingerprint of its handler source. A new, removed or edited route fails CI
  until its class is re-reviewed and its fingerprint updated (the failure
  prints the new value), and so does a browser script that calls an `/api/`
  path no route matches.
- `qa/ui-read-reach.json` is generated (`node scripts/generate_ui_read_reach.js`;
  do not edit it). It lists, per page and scope kind (an enclosure or a
  storage view on the main page), every `read`/`read-post` request the page's
  own scripts can send: method, route template, query keys, call sites and
  the target keys each one is bound to. It is extracted statically from the
  scripts each template loads (fetch wrappers, template-literal paths, query
  helpers such as `buildSelectionParams`, path builders such as
  `artifactUrl`). A route with a storage view in its path is reachable only
  on a storage-view scope. Every other class the scripts reach is listed
  under `declared_per_state` for review only. CI regenerates it and fails
  when the output differs, and a call site the extractor cannot resolve fails
  the generator.
- `qa/ui-coverage.spec.js` (fixture-only CI) scans the templates and browser
  scripts for interactive controls (buttons, links styled as buttons, selects,
  inputs, `details`, dialogs, elements with an interactive `role`, `tabindex`
  or inline handler, and `data-*` click hooks) and fails when one is not named
  in a state's `covers` or in `ignored_controls` with a reason. A hook with a
  literal value is keyed by that value (`[data-admin-view-button=backups]`), so
  a new tab or mode that reuses a hook still needs its own entry; dynamic
  values (bays) share one key. Its companion `qa/ui-coverage-primary-crawl.spec.js`
  (a separate file so CI can run it on its own leg) crawls the `ci: true` states on
  synthetic fixtures (including fixture variants for configurations such as
  write sign-in) at the `ci` widths and fails on any unexplained layout,
  contrast, heat-map or console finding, on an accessibility checker that did
  not run, on a request the guard refused, on a state that called a route its
  safety class does not allow, and on a `covers` key that no executed state
  rendered (unless listed in `render_gaps` with a reason).
- `scripts/ui_crawl.js` is the crawler. For every state and width it saves a
  full-page PNG, 1280x720 tiles at native resolution, `findings.json` and an
  `index.html` that lists each state's findings next to its tiles.

Checks the crawler runs on every state and width: text squeezed to fewer than
about four characters per line or broken inside a word, an empty grid or flex
track beside a squeezed sibling, page-level horizontal overflow, clipped,
truncated (without a tooltip) or overlapping controls, axe-core WCAG A/AA
violations (contrast and every serious or critical rule), relative heat-map
colours that turn a small value range into alarm colours, temperature-band
tiles whose colour differs from their rendered band (the drive's own
thresholds decide the band, so 49 C warm beside 50 C warning is fine), text
contrast on heat tiles against each label's own painted background,
console and page errors, failed requests, HTTP 400 or above, slow page ready
and slow requests, and, with `--baseline DIR`, a pixel diff against an earlier
crawl of the same state.

Coverage tiers:

| Change | UI coverage |
|---|---|
| Beta cut or final release | Full crawl of every state on the beta twin at 1600, 1920, 3840 and 390 px (390 best effort), with a cross-family review of the native-resolution tiles |
| PR that changes visible UI | Every state of the pages it touches, at 1600, 1920 and 3840 px (`--pages` and `--tier pr`) |
| Change with no visible UI (wiki grammar, backend only) | None beyond the CI spec |

Run it locally against the synthetic fixtures, or against a stack:

```bash
python scripts/build_ui_crawl_fixture.py --output /tmp/ui-fixture.json
node scripts/ui_crawl.js --fixture /tmp/ui-fixture.json --out /tmp/ui-crawl --ci
node scripts/ui_crawl.js --ui http://127.0.0.1:8080 --history http://127.0.0.1:8081 --out /tmp/ui-crawl --tier pr --pages main,fabric
```

A live crawl is read-only by default. The request guard admits only exact
method + path templates from `qa/ui-routes.json`, and plain reads only from
the running state's read allowlist: its page's own documents and static
assets (`reads` in `qa/ui-states.json`, never an `/api/` route) plus the
generated reach of the page and the target's scope kind
(`qa/ui-read-reach.json`). A generated read is admitted only bound to the
target: `system_id` and `enclosure_id` must be carried with the target's
values when the target has them, a `storage_view_id` it carries must be the
target's, and a storage-view route's `{view_id}` must be the target's view.
Appliance loads, writes, identify lights, read-heavy exports and forbidden
routes are never generated: they stay explicit per-state declarations with
budgets. An unknown route, a read outside the list, a read for another
system, enclosure or storage view, a forced appliance refresh or any write is
aborted and fails the run. Query booleans are read the way FastAPI reads them (`t`, `y`,
`on` and so on are true; any value that is not a clean false counts as
forced), and a backend handler with a `force`/`refresh`/`fresh` flag must
declare it in `query_classes`. Forced refreshes pass only when a state that
sends them declares them (`appliance_load` states, `--appliance-load`), or
when the page declares them as `load_requests` for the target's platform (the
QuantaStor startup re-check of locate lights): admitted only while the page
loads, once per load, bound to the target. A state whose steps click a saved
system (the admin page's `[data-existing-system-id]`) declares it as
`selects_system`: before its steps run, the crawler picks the run's
`--write-system` (not-applicable when the page does not list it) or else the
first listed system, pins the click to it and binds the state's reads to it,
so reads for any other system stay refused. A refresh state may declare
`follow_up_ms` (at most 60 s) for the requests its refresh chain sends after
the steps end: only its declared forced reads with budget left, bound to the
target, until that time passes or the next page load starts; a later
follow-up fails the run. Live write and identify actuation requires the
explicit `--allow app-write-revert,led --write-system ID --led-ledger FILE`
bindings. A signal prevents another app-local write and waits for the active
write to revert and verify before the process exits. IDENTIFY and CLEAR
requests use a durable lease generation that the application explicitly issues
for that bay and process boot before IDENTIFY can act. IDENTIFY and CLEAR carry
that generation and boot epoch; the application serializes it for the bay, so
a delayed IDENTIFY from a cleared or prior-boot generation is refused.
The watchdog keeps covering the generation until cleanup settles and verifies
the light off. The write system, target enclosure and captured object remain
bound throughout (the bay, or the enclosure for a rename, whose `object_id`
must match the target). Each write state reads its store through the app's API
(`semantic_reads`) before the write and after the revert and fails when they
differ. Every identify is a lease in the `--led-ledger` file (written and
fsynced with its directory before the request leaves; `--led-lease-ms`,
default 20 s, at most 120 s), timed on the monotonic clock so a wall-clock
step cannot extend it. An independent watchdog
(`qa/ui-crawl/led-watchdog.js`, started detached before the crawl) turns the
exact bay off when the lease expires or the crawler disappears, SIGKILL
included. Before every identify the crawler checks that the watchdog is alive
and heartbeating, and a supervisor thread in the crawler
(`qa/ui-crawl/led-supervisor.js`) keeps checking: if the watchdog stops, the
crawler turns its lights off itself and the run fails. The crawler also clears and verifies
on SIGTERM/SIGINT/SIGHUP, after a browser disconnect, at exit, at the start of
the next run, and with `--led-sweep`. Keep the ledger outside the run's `--out`
and reuse it across runs. A busy response that the application marks as not
sent still fails the state. The lease can clear only after CLEAR and settled
off readback. A gateway error, timeout or lost reply does not prove that the
press finished. After owner death the watchdog keeps trying for a bounded
recovery period, then exits nonzero with any unresolved leases intact. Before
using `--led-sweep --quiesced-led-request UUID`, independently establish that
the dead owner's exact request cannot still reach the bay. Use its request ID
from the ledger. The command clears and verifies that bay only; other leases
still block the crawl. Never delete the ledger to lift the hold.
Disk sync previews must show and dismiss their
confirmation and send nothing.

Exit status is derived from the evidence, never from the absence of a bad row:
0 ok, 1 states or captures errored, 2 safety gate failed (a revert, verify,
semantic store check or preview failed, a request was blocked, an admitted
write is unaccounted for, or a merged report is missing or malformed), 3 an
identify light could not be verified off. `findings.json` carries the same
result under `safety`, and `receipt.json` is written on every exit path.
The index groups repeated findings (same type and element pattern) into one
row with a count and example tiles, with severity, known/new and type filters;
`findings.json` keeps every raw finding. Set `BROWSER_CDP_URL` to use a remote
browser. Keep live-stack output out of the repository.

Adding a control: give it an `id` or a `data-*` hook, then add the key to the
`covers` list of the state that renders it, or add a state with its steps and
safety class. A control that only exists in one configuration (for example
the write sign-in panel) needs a state that reaches that configuration: an
unsaved form selection, or a `fixture_only` + `ci` state with a `variant`
fixture page (see `scripts/build_ui_crawl_fixture.py`). A script change that
sends a new plain read needs no hand declaration: regenerate
`qa/ui-read-reach.json` and review the diff (the read becomes admitted on
that page and scope kind, bound to the target). Adding a route: add it to `qa/ui-routes.json` with its
class and reason; a route whose body names an object (an alias) lists it in
`object_keys`, and its write rules bind it to a captured placeholder. When a crawl finds a real
defect that will be fixed separately, add it to `known_findings` with the issue
number and remove the entry with the fix.

The switching and ESXi suites are live-appliance contracts, not portable fixture
tests. Run them only against an intentionally configured stack:

```bash
PLAYWRIGHT_LIVE_APPLIANCE_QA=1 npx playwright test qa/ui-switching.spec.js qa/esxi-smoke.spec.js
```

If using non-default URLs, pass explicit base URLs:

```bash
PLAYWRIGHT_BASE_URL=http://127.0.0.1:8080 npx playwright test
PLAYWRIGHT_ADMIN_BASE_URL=http://127.0.0.1:8082 npx playwright test qa/admin-operations.spec.js
```

### Tier 3: Release / Full Validation

`docs/RELEASE_CHECKLIST.md` is the mandatory release gate. Do not replace it
with this file.

Release/full validation includes, as applicable:

- full Python unit discovery
- targeted Python suites for touched high-risk areas
- Python compileall
- JavaScript syntax gates
- `git diff --check`
- Docker dev build and health
- optional-sidecar runtime matrix
- full Playwright/browser gates
- feature-specific live API/UI gates
- public-demo artifact checks
- performance harnesses
- Linux QA restore gate
- release wrap validation
- post-publish GHCR/deployment sniff tests

Do not push a release tag until the release wrap evidence table has every
pre-tag gate recorded as `Pass` or justified `N/A`.

## Branch and CI policy

CI runs on every branch push and on pull requests targeting `main`. The
all-branch push contract keeps pre-PR validation independent of naming prefixes;
contributors may use descriptive prefixes such as `feat/`, `fix/`, `refactor/`,
`docs/`, `perf/`, `test/`, `ci/`, `codex/`, or `claude/` without creating a CI
coverage gap. Tag pushes are not part of this preflight workflow.

A branch push whose branch already has an open pull request skips the preflight
jobs, because that pull request's own run already covers the same commit. The
`Run routing` job makes that decision and the gated jobs report `Skipped`,
which satisfies a required check; superseding the duplicate by cancellation
would report `Cancelled`, which does not. A zero-result lookup receives one
15-second recheck to cover GitHub's pull-request visibility delay; API failures
and a second zero result run the full branch preflight. Before a pull request
exists the branch push still runs every job. CodeQL follows the same rule: it
analyses pushes to `main`, pull requests targeting `main`, and the weekly
schedule.

## CI blocking policy

The following pull-request checks are release-blocking and required for `main`:

- `Diff hygiene`
- `Python compile and unittest (3.12)`
- `Python compile and unittest (3.14)`
- `Bounded Ruff`
- `Production container smoke`
- `JavaScript syntax and npm lock`
- `Checked-in public demo artifact`
- `Admin clean-room browser QA`
- `Image-only upgrade smoke`
- `Changelog entry` (pull requests only; see "Changelog And Release Notes")

Each `Python compile and unittest (<version>)` check is a gate job over
four parallel shard jobs (`Python unittest shard (<version>, <shard>)`). The
shards split the test modules by the `SHARDS` table in
`scripts/run_test_shard.py`; the gate downloads every shard's result and fails
unless each one ran and passed on that Python version, so a shard that failed,
was skipped, or never uploaded a result turns the required check red. Each result
lists the identity (`module.Class.test_method`) of every test the shard collected,
started and completed. The gate also runs `run_test_shard.py discover` on the same
checkout, which finds the expected identities from the test files themselves, not
from the shard table and not from any committed file, and refuses an import error,
a module that raises `SkipTest` at import, a module with no tests and a duplicate
identity. `verify` then requires every discovered test to have completed exactly
once across the shards and names each test that no shard ran, that ran twice, or
that ran without being discovered. Method- and class-level skips still count as
completed; a `setUpClass` skip that stops tests from starting does not. Adding a
test needs no count file and no regeneration step.

On pull requests the gate also discovers the identities of the base commit (in a
separate worktree, with this checkout kept off the import path) and runs
`run_test_shard.py compare`. A test present at the base and gone from the pull
request, including a rename or a deletion paired with an addition, fails the check
and is listed in the job summary. If the removal is intended, a maintainer applies
the `tests-removed-ok` label and reruns the `Python compile and unittest` jobs; the
label is read live. Pushes to `main` run the same comparison but only report. The
comparison is a guard against unnoticed removal, not a trust boundary: it runs in
the pull request's own workflow with the pull request's `run_test_shard.py` and
test code, so a pull request that edits `.github/workflows/ci.yml`,
`scripts/run_test_shard.py` or the test code discovery imports can switch it off.
Review such an edit with the same attention as a test removal. Every
`tests/test_*.py` module must sit in exactly one shard; `run` refuses to start
otherwise and `tests.test_unittest_shards` asserts the same partition. Report-only
coverage runs on the 3.14 shards with coverage's `sys.monitoring` core and is
combined in the 3.14 gate. The gate fails when line and branch coverage of
`app`, `admin_service`, `history_service` or `scripts` drops below the floor in
its `Keep coverage above the floor of each package` step. The floors sit one to
two points under the measured value and are raised by hand. The per-shard
collection itself is report-only. CodeQL is report-only until
repository branch protection explicitly makes it required. `Image-only upgrade smoke` (the previous public release upgraded by
`JBOD_UI_IMAGE` only, then rolled back, by `scripts/run_image_upgrade_smoke.py`)
is required on `main`. `Hardened, interrupted and segmented upgrade smoke` runs
the same script's longer `hardened`, `interrupted-migration` and
`segmented-catalog` scenarios on every pull request and is report-only until
branch protection adds it.
`Topology mutation tests (<part>)` runs the Storage Fabric Topology mutation
harness under `tests/mutation/` (four frontend shards and the backend). On pull
requests it runs when any of these change: Storage Fabric Topology files
(`app/services/sas_fabric*.py`, `app/static/sas_fabric*.js`,
`app/static/sas_fabric_topology.css`, `app/templates/sas_fabric.html`), the
listed topology tests plus `tests/js/fabric_aggregate_provenance.test.js` and
`tests/test_topology_mutation_runners.py`, the fixtures and helpers those tests
read (`tests/fixtures/sas_fabric/**`,
`tests/js/helpers/fabric_topology*.js`,
`tests/js/helpers/topology_node_names.js`, `qa/ui-states.json`,
`qa/ui-crawl/**`, `scripts/build_ui_crawl_fixture.py`,
`scripts/build_current_source_browser_fixture.py`,
`scripts/preview_system_sas_fabric.py`, `tests/inventory_fixtures.py`,
`tests/topology_generality_fixtures.py`, `tests/test_snapshot_export.py`,
`tests/test_history_bulk_bounds.py`, `tests/wait_bounds.py`),
`tests/mutation/**`, package or requirements locks, or
`.github/workflows/ci.yml`. Other `app/**` and `history_service/**` production
imports and `tests/test_inventory.py` (only `build_inventory_service`,
re-exported from `tests/inventory_fixtures.py`, is imported by
`tests/test_sas_fabric.py`) wait for pushes to `main`. On pushes it keeps the
full read-closure scope (any file the runners mutate, import or read; a contract
test holds the scope to that set, a rename counts as both of its paths, and each
runner's unmutated run fails when its tests read a tracked file the wide filter
misses), and pushes to `main` run in their own uncancelled concurrency group so
back-to-back pushes cannot cancel an in-progress or queued run and drop the
mutation check. On manual dispatch it always runs; otherwise it reports that it
does not apply.
The frontend runner first tries the one test file that
`tests/mutation/topology_frontend_killers.json` names for a mutant and runs all
stages when that file does not catch it, so a missing or outdated entry only
costs time. The log names the file that caught each mutant; refresh the list
with `--write-killers` when many mutants or tests change.
On Linux, pass `--trace-opens` to the frontend runner to use the same `strace`
child-process coverage as CI, including children that clear their environment.
A selected backend module with only skipped tests is not an exercised baseline.
A mutant counts as killed only when a test the run collected fails on an
assertion or on an exception thrown from the product code. A mutant that
survives and is not listed with a reason in
`tests/mutation/topology_equivalent_mutants.json`, a mutant that cannot be
planted, a missing module or import error, a test file that does not load or
runs no test, a run that reports no test count, and any failure from test or
harness code (a fixture, a hook, an exception a test's own code throws), even
beside an assertion that failed, fail it.
`Disposable release fixtures (advisory)` runs on relevant same-repository PRs,
nightly on `main`, and on manual dispatch. Each run uses a GitHub-hosted
`ubuntu-latest` VM with its own Docker daemon. Fork PRs do not run the job.
The job builds once, shares one running matrix variant with the browser and
perf checks and has a 25-minute cap. It adds no dependency to required checks.
See the [release checklist](docs/RELEASE_CHECKLIST.md) for what it does not test.

Publish workflows are release gates,
not ordinary pull-request checks. `PR type labels` is a labelling helper, not a
check. If a check name changes, update branch protection and this list together
after the new workflow has run successfully.

### Trusted test-removal check

`Test removal admission` runs from the base branch alongside the existing
blocking dynamic comparison. It reads the synthetic merge and its first parent
as Git objects, never as executable code. It compares static unittest IDs,
including inherited test methods. Imports, helper edits and added tests need no
label unless an ID disappears. The Python 3.12 reader requires regular source
blobs no larger than 2,000,000 bytes. Unreadable or ambiguous declarations
fail the check; a label does not waive that error. Test generation and application code
run during imports can change what unittest discovers without changing a
static ID: `del Class.test_x`, a test reassigned to `None`, `setattr` on a test
class, a `load_tests` hook or a skip decorator inside `tests/` all pass this
check. Reviewers look for those. The dynamic comparison catches the ones that
remove an identity, and it stays required.

For a deliberate removal, apply `tests-removed-ok` after the latest push. A
label left on from an earlier head does not count: remove it and reapply it.
The trusted check uses the source branch's recorded update, not the date in
the commit. Equal timestamps or unavailable evidence do not prove approval.
If the merge ref does not yet match the event head, rerun the check after it
updates; resolve any merge conflict first. Re-run the dynamic jobs to reread
the label as before.

After the base workflow lands, verify a fresh `pull_request_target` run from
`test-removal.yml` for the current head before adding `Test removal admission`
to branch protection. A matching check name alone does not establish its
source: branch protection can bind a required check to the GitHub Actions app,
not to a workflow file, and a pull request can add a job with any name.
Workflow runs of outside contributors wait for a maintainer's approval; before
approving one, read its changes under `.github/`. The dynamic comparison remains required before and after activation.

## High-Risk File Rules

Treat these files as high-risk:

- `app/services/inventory.py`
- `app/services/sas_fabric.py`
- `app/static/app.js`
- `app/static/sas_fabric_view.js`
- `admin_service/static/admin.js`
- backup/import/export paths under `history_service/` and `admin_service/`

Rules for high-risk files:

1. Read relevant tests before editing.
2. Prefer small, reviewable changes.
3. Do not hardcode lab-only hostnames, system IDs, controller numbers, SAS
   addresses, slots, serials, chassis assumptions, or private network details.
4. Preserve source labels and capability boundaries.
5. Preserve stable slot/storage-view identity and history scope IDs.
6. Keep unsupported actions visibly unavailable with a reason.
7. Add or update fixtures/tests for new parser, topology, UI, admin, or backup
   behavior.
8. Run targeted Tier 1 checks at minimum.
9. Escalate to Tier 2 when UI/runtime behavior can regress.
10. Use Tier 3 and the release checklist for release work.

Additional notes by area:

- `app/services/inventory.py`
  - Preserve platform-specific collection seams.
  - Avoid changing source precedence without tests.
  - Do not let weak BMC/platform evidence overwrite stronger host-side identity.

- `app/services/sas_fabric.py`
  - Keep Storage Fabric read-only.
  - Preserve raw/evidence fields needed for support.
  - Label observed, inferred, weak, partial, unavailable, and unsupported states.

- Main/static JavaScript
  - Avoid geometry/rendering churn unless fixing a regression.
  - Watch for nested scroll, overflow, column overlap, first-click selection,
    stale selection, and source-label regressions.
  - Harden embedded JSON/script escaping when data crosses into HTML/JS.

- Admin service and admin JavaScript
  - Preserve explicit sidecar guardrails.
  - Treat backup import/export as sensitive.
  - Validate archive member paths and restore targets defensively.
  - Do not imply public-facing/cloud exposure is supported.

## History schema changes

`CURRENT_SCHEMA_VERSION` and `MIN_SUPPORTED_SCHEMA_VERSION` in
`history_service/store.py` are the on-disk contract. A build refuses a database
stamped newer than it knows, before writing anything.

- An additive change (new table, column or index, a resumable backfill) must
  stay readable by the previous release. Prove it with a fixture test such as
  `tests/test_history_released_schema_upgrades.py`, and add the new release's
  `SCHEMA` under `tests/fixtures/history_released_schemas/`.
- A change the previous release cannot read has one rollback policy: restore
  the backup taken before the upgrade and accept losing writes made after it.
  Do not write down-migrations. The pull request must:
  1. bump `CURRENT_SCHEMA_VERSION`;
  2. make startup copy the database next to it, as a verified pre-upgrade
     snapshot, before the first write of the migration, and fail closed if the
     copy fails;
  3. add an interrupted-migration test for every new phase, as the existing
     ones do;
  4. add a `Breaking changes` or `Upgrade notes` changelog bullet that says
     rollback means restoring the pre-upgrade backup and losing later writes;
  5. update the rollback rows of the table in `wiki/Upgrading.md`.

## Things that must move together

Some strings, files and declarations in this repository are load-bearing: a
test, a workflow, a generated artifact or a second copy depends on them
byte-for-byte. Changing one without the others fails CI, or worse, passes CI
while making a claim the code no longer keeps. Before you edit any of the items
below, find every dependant listed next to it and change them in the same
commit.

When you add a new dependency of this kind, add it here, and if the dependency
lives in code, add a short comment at the site naming this section so future
editors can discover it there too. Existing sites are not all backfilled with
that comment yet; the table below is the authoritative list either way.

| If you change | Also change | Why |
| --- | --- | --- |
| Any file listed in `PUBLIC_DEMO_INPUT_PATHS` (`scripts/public_demo_inputs.py`): `app/main.py`, `app/config.py`, `app/static/app.js`, `app/static/style.css`, `app/templates/*.html`, the services and images it names | Nothing in the pull request. Do not rebuild the public demo or recapture screenshots. The demo is rebuilt once per release (see "Public Demo And Fixture Policy") | Pull-request CI checks that the checked-in demo is an exact build of the commit it records. `scripts/validate_release_wrap.py` and the GHCR release workflow refuse a release whose demo was not rebuilt from the release source |
| A Python module that a declared demo input imports (for example a new helper imported by `app/config.py`) | Add it to `PUBLIC_DEMO_INPUT_PATHS` and to the mirrored list in `tests/test_public_demo_deterministic.py` | `test_shared_input_graph_covers_recursive_local_python_imports` checks the source graph; the all-PR CI workflow needs no per-path mirror |
| `public-demo/index.html` | `docs/images/screenshots/manifest.json`, the two PNGs under `docs/images/screenshots/` and their byte-identical copies under `wiki/images/`, and the review record `docs/PUBLIC_SCREENSHOT_REVIEW.md` (revision, artifact hash, per-image hash, `PASS`) | `tests.test_public_screenshots` and `scripts/check_public_screenshots.py` bind the manifest to the exact artifact bytes; a Windows capture produces different bytes, so capture on Linux |
| A backup scheduler route, the `backups:` config.yaml section or the archive status file (`history_service/backup_scheduler/`) | The public contract in `admin_service/routes.py` (`/api/admin/backups/*`), `ADMIN_ROUTE_MATRIX` in `tests/test_route_contracts.py`, `SIDECAR_OWNED_CONFIG_KEYS` in `app/config.py`, `app/services/backup_health.py`, and the scheduler service in both Compose files plus `docker-compose.nonroot.yml` | The admin UI is built against the route contract; the UI must not flag `backups:` as an unknown key; `/healthz` reads the status file schema; `tests.test_container_contract` pins every Compose service's mounts, users and capabilities |
| Any user-visible string the snapshot page shows | `qa/public-demo.spec.js` (Playwright assertions on the demo page) and the `tests/js` assertions that pin it | The CI job named `Checked-in public demo artifact` runs those specs, and only the first mismatch is reported per run |
| `downsampling_label` and other values that look like copy but are compared in code (`"None"` is a sentinel read by two consumers in `app/static/app.js`) | Every consumer, or leave the value alone and change only the neighbouring note | A plain-language rename turns a sentinel into a false positive |
| A warning or note that states where data came from (live data, cached topology, fallback geometry) | Only reword in a way that keeps the same claim; if the source is uncertain, say less, not more | Bay geometry is safety-relevant: an operator who believes a drawing came from live data may pull the wrong drive |
| A change an operator could notice | One new `changelog.d/<N>.<section>.md` fragment named for the pull request number, not an edit to `CHANGELOG.md` | The `Changelog entry` gate requires an added fragment; `scripts/changelog_fragments.py collect` writes `CHANGELOG.md` at release time, so pull requests never conflict there |
| A main UI, admin or history service route or its authorization | Review its method and auth classification in `tests/test_route_contracts.py`, including routes that do not use `APIRoute`. A read-only POST needs a named exception | The test checks UI dependencies, admin middleware and the history refresh handler. The crawler class in `qa/ui-routes.json` describes what the crawler may do, not who can call the route |
| A new `tests/test_*.py` module | `WINDOWS_PORTABLE_TEST_MODULES` or `WINDOWS_EXCLUSIONS` in `scripts/dev_check.py`, and one shard tuple in `SHARDS` in `scripts/run_test_shard.py` (keep it sorted) | `tests.test_dev_check` fails on an unclassified module; the shard runner rejects a module outside every shard |
| An added or generated Python unittest | Nothing else. There is no count file to update | The required gate discovers every test identity on the checked-out commit and fails unless each one completed exactly once across the shards |
| A removed or renamed Python unittest | The `tests-removed-ok` label on the pull request, applied by a maintainer after reading the removal list in the `Python compile and unittest` job summary | The gate compares the pull request's test identities with its base and fails on any that disappeared, including a deletion paired with an addition that keeps the count the same. The label acknowledges the listed removals; it does not waive the completeness check |
| `.github/workflows/ci.yml` gate steps, `scripts/run_test_shard.py`, or how test modules load | The same reviewer attention as a test removal | The removal check runs from these files as the pull request has them, so an edit to them can switch it off; it guards against unnoticed removal, not against a change that disables it |
| Serial numbers, WWNs, hostnames or addresses in any tracked text, including tests and fixtures | Use the synthetic forms the privacy scan accepts (`SANITIZED-` serials, `host.example.test`-style hosts, `192.0.2.x` addresses) or add a reviewed exception in `tests/public_text_privacy_exceptions.json` with a reason | `tests.test_public_doc_privacy` pins every finding by file, category and value hash |
| A wiki page added or removed | The page count in `scripts/check_public_docs.py`, the page set in `tests/test_public_docs_contract.py`, and `wiki/_Sidebar.md` (the inventory under `docs/archive/` is a historical baseline and is not updated) | `check_public_docs.py` and the docs contract test count and enumerate pages |
| `.env.example` comment wording that a test quotes (for example the `latest remains the compatibility default` sentence) | The quoting test in `tests/test_ghcr_release_contract.py`, or keep the sentence | The test pins the sentence |
| The standalone ownership helper (`scripts/prepare_nonroot_bind_mounts.py`) | The pinned download URL and SHA-256 in `wiki/Troubleshooting.md` | The no-checkout repair runs as root. Pin a published revision and verify its bytes before recommending it; `tests.test_nonroot_migration` exercises the documented copy |
| The deployment writer fence: the `writer-fence` folder name, the `/run/writer-fence` mount target or the image `ENTRYPOINT` | `WRITER_FENCE_NAME` in `scripts/prepare_nonroot_bind_mounts.py`, `DEFAULT_FENCE_DIR` in `app/writer_fence.py`, the `./writer-fence:/run/writer-fence:ro` mount on every service in `docker-compose.yml` and `docker-compose.dev.yml`, the `bind_paths` allowlist in `scripts/run_compose_runtime_matrix.py`, `.gitignore`/`.dockerignore`, and the ownership-helper text in `wiki/Troubleshooting.md` and `scripts/README.md` | The helper's exclusive lock only excludes writers that lock the same directory; a renamed folder or a missing mount leaves containers running unfenced (#884) |
| A behaviour or policy that a workflow, a contract test, `CONTRIBUTING.md`, `CHANGELOG.md` and the PR body all describe (CI triggers, defaults, auto-stop) | All of them, in the same change; a revert that leaves one surface asserting the old behaviour is not a revert | `tests/test_ci_contract.py` and `tests/test_container_contract.py` assert the documented policy against the live files |
| A pin in `requirements.txt` (added, removed or bumped, including by Renovate) | `requirements.lock`. The self-hosted Renovate run owns Python updates: its `pip-compile` manager (`renovate.json`) bumps the pin and reruns the command in the lock's first lines, so both files change in the same commit. Dependabot no longer updates Python. For a hand edit, or when a Renovate PR reports an artifact error, run the same command from the repository root (lock generated with uv 0.11.15): `uv pip compile requirements.txt --universal --python-version=3.12 --generate-hashes --output-file=requirements.lock`. Keep every option in `--option=value` form; Renovate cannot rerun `-o` or a space-separated value. `uv.toml` sets `no-build = true` so resolution refuses dependencies that need build-backend execution before PR review. Keep that policy active: do not set `UV_NO_CONFIG` or pass `--no-config` when generating an update. An sdist-only release that needs metadata builds must fail as an artifact error, not execute its backend in the Renovate worker | The image installs only from the lock with `pip install --require-hashes`, so every direct and transitive package is fixed by version and hash. `tests/test_container_contract.py` fails when a direct pin and the lock disagree; `RenovatePolicyContractTests` in `tests/test_ci_contract.py` fails when the lock header, the `pip-compile` config or the Dependabot split drifts |

When a change of this kind is deliberate, say so in the PR body under Risks and
name the surfaces you updated, so the reviewer can check the set rather than
rediscover it.

## Public Demo And Fixture Policy

The checked-in public demo is reproducible from synthetic public repository
state. Its normal input is the schema-validated fixture at
`tests/fixtures/public_demo/public_demo.json`.

Rules:

1. Every fixture value must be invented, deterministic, and public-safe. Do not
   derive fixture bytes from local history, config, profiles, caches, logs, live
   systems, or private issue/archive material.
2. Normal generation must ignore operator config and ambient local data. A clean
   checkout rebuilds the same bytes when the recorded source revision is passed
   to `python scripts/build_public_demo.py --output public-demo/index.html --source-revision <full-source-commit>`.
3. Generated public-demo artifacts are produced by the builder, never by manual
   edits.
4. The builder and checker share one centrally declared semantic input graph.
   The checked-in artifact must always be an exact build of the reachable
   commit it records.
5. The public demo is rebuilt when a stable release is cut, not in ordinary
   pull requests or prereleases such as `v0.24.0-beta.1`. A pull request that
   changes a declared input leaves
   `public-demo/**`, the screenshots, and the review record alone. Release
   preparation rebuilds the demo from the release source, recaptures the
   screenshots on Linux, and records the pixel review. The release checks
   (`check_public_demo_artifact.py --require-current`,
   `validate_release_wrap.py --public-demo-only`, and the same check in
   `.github/workflows/publish-ghcr.yml`) fail until that is done; for a
   prerelease they skip the demo (see "Prereleases" in
   `docs/RELEASE_CHECKLIST.md`).
6. Any future local-history conversion must be an explicit maintainer-only tool
   that writes the bounded public fixture. Fixture review, artifact regeneration,
   and publication remain separate later steps.
7. Public-demo output must not contain real hostnames, private IPs, serials,
   WWNs/SAS addresses, keys, configured system names, credentials, or secrets.

For a stable release, squash-merge the version bump and final demo inputs into
`main` first. In a separate artifact-only PR, generate `public-demo/index.html`
with `--source-revision` set to the **landed squash commit**, not a commit from
the source PR. Follow [Public demo rebuild](docs/RELEASE_CHECKLIST.md#public-demo-rebuild)
for the build and screenshot review. Then verify the artifact PR from a clean
checkout:

```bash
python -m unittest tests.test_public_demo_fixture tests.test_public_demo_deterministic -v
python scripts/build_public_demo.py --output public-demo/index.html --check
python scripts/check_public_demo_artifact.py public-demo --require-current
python scripts/check_public_docs.py
python scripts/check_public_screenshots.py
slot_focus_artifact="$(mktemp "${TMPDIR:-/tmp}/truenas-jbod-ui-slot-focus-XXXXXX.html")"
trap 'rm -f -- "$slot_focus_artifact"' EXIT
python scripts/build_current_source_browser_fixture.py --output "$slot_focus_artifact"
PUBLIC_DEMO_ARTIFACT=public-demo/index.html SLOT_FOCUS_ARTIFACT="$slot_focus_artifact" npx playwright test qa/public-demo.spec.js
```

A local build does not publish. Pull requests and pushes to `main` run
verification only and do not deploy. An owner-approved `workflow_dispatch` run
publishes the reviewed `public-demo/**` bytes. Commit, push, merge, exact-byte
approval, publication, and public readback remain separate gates.

`docs/PUBLIC_DEMO_PRODUCT_BRIEF.md` says what the demo is for and what it must
not show. `docs/PUBLIC_SCREENSHOT_REVIEW.md` is the exact-byte review record
for the checked-in desktop screenshots.

The separate [setup package format and build](docs/SETUP_PACKAGE.md) describes the offline builder served next to the demo.

## Live Data Cautions

Live data is evidence, not universal truth.

- Summarize counts, statuses, source availability, and health instead of dumping
  raw API, admin, backup, import/export, logs, or history payloads.
- Scrub or avoid private identifiers in docs/tests:
  - hostnames
  - private IP ranges
  - serial numbers
  - WWNs/SAS addresses
  - configured system labels
  - user names
  - keys/tokens
- Do not use live-only data to make tests pass in a clean checkout.
- If a live behavior matters, convert it into a sanitized fixture or document it
  as a live/integration validation step.

## House rules

These rules apply across the main UI, Admin, and History. API fields, setting
names, and metrics keep their existing names. See "Operator-Facing Wording
Guidance" below for source-labeling and platform-specific wording.

1. **Colour.** Red means a fault or failed action. Yellow means partial, stale,
   or needs attention. Blue means unknown, selected, or standby, always paired
   with the word. Green means checked and good. Grey means empty, not used or
   not supported. A lit Locate light keeps its own colour and symbol; it is not
   a warning.
2. **Words.** In operator-facing text, use `bay` (not `slot`), `disk` (not
   `drive`), `enclosure`, `system`, `Locate light`, `bay assignment`, `Admin`,
   `offline copy`, `Full backup`, and `Settings backup`.
   - Good: "Turn on the Locate light for Bay 04 to find the failed disk."
   - Bad: "Activate the locator LED on Slot 04 to find the failed drive."
3. **Not known.** Say `not read` when the app could not look, `not reported`
   when the device did not return a value, and `none` only when the app looked
   and found zero.
   - Good: "SMART errors: not read (SSH timed out)."
   - Bad: "SMART errors: none" (when the SSH check timed out).
4. **Risky actions.** Use the danger style, require a confirmation that names
   what is affected, and focus `Cancel` by default.
5. **Messages.** Say what happened, what it affects, and what to do next. After
   a timeout on a change, say `result unknown`, not `failed`.
   - Good: "Locate light request timed out for Bay 04. Result unknown; the bay
     light may have changed. Refresh the enclosure or check the chassis before
     pulling a disk."
   - Bad: "Identify failed (request timed out)."
6. **Times and units.** Show the reader's local time with the time zone named,
   one relative-time style, and one byte format.
7. **Look.** Match the main UI's visual style from one shared stylesheet used
   by all three UIs.
8. **Code.** Use one error shape, one meaning per HTTP status code, one default
   per setting, and one shared helper per job across all three services, unless
   a comment, a test, or a closed issue says why they differ.

## Operator-Facing Wording Guidance

Use wording that helps operators understand what the app knows, where it came
from, and what is safe to do.

Prefer:

- `read-only`
- `source-labeled`
- `observed from ...`
- `inferred from ...`
- `unavailable because ...`
- `unsupported on this platform/path`
- `partial evidence`
- `capability depends on ...`
- `Storage Fabric path context where evidence exists`

Avoid:

- implying all platforms expose identical features
- implying weak or inferred evidence is physical certainty
- calling unsupported capabilities `broken`
- promising ESXi RAID-management actions
- implying the app installs packages on TrueNAS or Quantastor appliances
- reframing the local/LAN/headless admin sidecar as inherently wrong
- describing history/admin sidecars as dev-only helpers; they are supported
  deployment options

Platform-specific wording:

- CORE can be described as the deepest validated physical/SAS reference path.
- SCALE/Linux should be described as Linux/SES/profile/source dependent.
- Quantastor should preserve REST-first plus optional SSH/CLI/SES wording.
- [Proxmox VE cluster inventory](docs/PROXMOX_VE.md) is API-only. Member disk
  lists do not establish enclosure positions or SAN paths.
- ESXi is read-only; no RAID management. BMC-backed identify is only where
  validated.
- BMC/IPMI evidence should be capability-scoped and should not replace stronger
  host-side facts.

## Changelog And Release Notes

Every pull request that operators could notice records itself in one changelog
fragment under `changelog.d/`, and the GitHub release body is generated from
pull request labels plus `CHANGELOG.md`, which the release writes from those
fragments. A pull request does not edit `CHANGELOG.md`. The rules:

- **One fragment per entry**, named `changelog.d/<N>.<section>.md`, where
  `<N>` is the pull request number and `<section>` is one of `breaking`,
  `upgrade`, `security`, `added`, `changed`, `fixed`, `performance`, `docs`,
  `internal`. A second and later entry in the same section is
  `changelog.d/<N>.<section>.<k>.md`, with `k` from 2. The file holds the text
  of one bullet as one inline paragraph: past tense, no leading `- `, no
  heading, no HTML comment, no raw HTML (`<` followed by a letter, `/`, `!`
  or `?`, in backticks too; write a placeholder as `NAME` or `{name}` and
  describe a tag in words), no link reference definition, no control or
  formatting character such as a tab, at most 4096 bytes,
  wrapped at about 80 columns. `changelog.d/README.md` has the format and two
  examples. A pull request may add more than one fragment (for example `fixed`
  and `upgrade`).
- **Only your own number.** Every fragment a pull request adds is named for
  that pull request's number; the gate refuses any other name and says the
  name to use. A pull request that carries work from other pull requests (a
  staging branch) names its fragments with its own number; that fragment is
  the entry for the staged work. Release coverage still asks for each inner
  pull request, so the maintainer applies `no-changelog` to each inner pull
  request, before or after merge; coverage reads labels from the merged pull
  request records.
- **No `#N` inside parentheses.** Do not write your own pull request number in
  the text; the release appends `(#N)` from the file name. Any `#N` inside
  parentheses is refused, because the release tooling reads every `(#N)` as a
  pull request reference. A plain mention of an issue or another pull request
  in the sentence is allowed, for example `see #123`.
- **Other pull requests' fragments stay.** A fragment that is already on `main`
  belongs to its pull request: deleting, renaming or editing it, or changing
  its mode, is refused, even with `no-changelog` or `dependencies`. A
  maintainer applies the `changelog-edit-ok` label after reading the diff,
  for example on a revert, or on the release pull request that collects the
  fragments; it waives that protection and nothing else. On a release, the
  coverage run on the new section is what catches a lost number.
- **Subsections**, in this order: `Highlights`, `Breaking changes`,
  `Upgrade notes`, `Security`, `Added`, `Changed`, `Fixed`, `Performance`,
  `Docs`, `Internal`, matching the fragment sections. There is no
  `highlights` fragment: Highlights hold three to five one-sentence release
  themes written at release time.
- **Upgrade notes rule.** A pull request labelled `breaking` must also add a
  `breaking` or `upgrade` fragment that starts with the variable, file, or
  action the operator must handle and says what to do.
- **Existing entries.** The bullets already under `## Unreleased` in
  `CHANGELOG.md` were written before fragments; they stay as they are until
  the next release folds them in, and the fragments are added after them.
- **Labels drive the release body.** `.github/workflows/pr-labels.yml` derives
  a label from the conventional title prefix, after stripping a leading
  `[tag]`: `feat` to `enhancement`, `fix` to `bug`, `perf` to `performance`,
  `docs` to `documentation`, `test` to `tests`, `ci` to `ci`,
  `refactor`/`chore`/`build` to `internal`, `security` (type or scope) to
  `security`, and a `!` after the type or scope (`feat!:`, `fix(api)!:`) adds
  `breaking`. It runs from `main` on every merge and once an hour, never in the
  pull request, so a label can take up to an hour. Changing the title swaps the
  type label. A type label somebody added or removed by hand after the last
  title change stays as it is; `security` and `breaking` are only ever added
  automatically, so a hand-applied one stays too. Run the workflow by hand from
  `main` when a label is needed at once.
  `.github/release.yml` maps those labels to the categories Breaking changes,
  Security, Features, Fixes, Performance, Documentation, Dependencies, and
  Internal. Dependencies precedes Internal so a Dependabot pull request that
  also carries `internal` remains categorized as a dependency.
- **`no-changelog` escape.** Apply the `no-changelog` label to a pull request
  that is invisible to operators (tests-only, CI-only, tooling). It needs no
  entry and is excluded from the generated release notes. Re-run the
  `Changelog entry` job after applying the label; it reads labels live.
  The `dependencies` label (Dependabot) skips the entry gate the same way,
  but those pull requests still appear in the release body under
  Dependencies. A tests-only or tooling pull request may instead add an
  `internal` fragment. Advisory mode softens only a missing or invalid entry;
  a fragment named for another number and a change to another pull request's
  fragment fail in advisory mode too.

### How to satisfy the `Changelog entry` check

1. Open the pull request as a draft. The number does not exist before
   `gh pr create`, so the first run of the job fails; that is expected.
2. Read the number with `gh pr view --json number --jq .number` and add the
   fragment named for it, for example `changelog.d/1234.fixed.md` containing
   `Kept the last inventory visible when a refresh is superseded.` Check it
   with `python scripts/changelog_fragments.py check` and
   `python scripts/check_changelog_entry.py --base origin/main --pr <N>`.
3. Push that as the next commit. The job re-runs and passes.
4. If the change is invisible to operators (tests-only, CI-only, tooling),
   apply the `no-changelog` label instead and re-run the job; it reads labels
   live, so no new commit is needed.

Outside contributors cannot apply labels, so the gate runs in advisory mode for
them: `scripts/check_changelog_entry.py --advisory` prints the same guidance and
exits 0 for a missing or invalid entry, and a maintainer applies the label or
adds the fragment before merge. The
workflow selects the mode from the pull request's `author_association`; `OWNER`,
`MEMBER`, and `COLLABORATOR` remain blocking.

Three scripts enforce this:

- `scripts/check_changelog_entry.py` runs as the `Changelog entry` job on
  every pull request. First, before the labels and in advisory mode too, it
  refuses a fragment the diff adds (including a rename or copy target) that
  is not named for this pull request, and any change to a fragment already on
  the base (deleted, renamed, edited, mode or type changed), release cuts
  included, unless the pull request carries `changelog-edit-ok`. Then,
  unless `no-changelog` or `dependencies` is set, it requires the diff to add
  at least one valid fragment named for this pull request, and a `breaking`
  or `upgrade` fragment when `breaking` is set. An invalid fragment (bad name,
  unknown section, empty, longer than 4096 bytes, a heading, an HTML comment,
  raw HTML, a link reference definition, a line that starts an ordered list
  item or a blockquote, a control or formatting character, a
  `#N` inside parentheses) fails with
  the file and the reason. An edit to `CHANGELOG.md` alone does not count;
  the failure names the fragment to add. The one exception is a release cut: a
  pull request that introduces the first release heading and adds a bullet
  naming itself in that new section passes as before.
  In CI "the base" is the first parent of the merge commit the job checks
  out, so fragments that other pull requests merged since this one opened are
  not counted against it.
- `scripts/changelog_fragments.py` validates fragments (`check`), prints
  `## Unreleased` with the fragments merged in (`preview`) and, at release
  time, writes them into `CHANGELOG.md` (`collect --version X.Y.Z --date
  YYYY-MM-DD`), each ending in the `(#N)` of its file name. It reads no Git
  history. `collect` deletes only fragments whose bytes are still the ones it
  read; when a deletion fails after the write it goes on with the rest, exits
  non-zero and lists the files still present. It refuses to collect the same
  version twice.
- `scripts/check_release_changelog_coverage.py <previous tag> "<section
  header>"` runs during release prep. It collects merged pull request numbers
  from `git log <tag>..HEAD` squash and merge subjects and from
  `--merged-prs-json <file>`, produced with
  `gh pr list --state merged --limit 1000 --json number,mergedAt,labels,mergeCommit,baseRefName,headRefName,isCrossRepository`
  (squash subjects lose the number when the merge title is edited). For
  `"## Unreleased"` the target section includes the fragments, each with the
  `(#N)` of its file name, and a fragment whose number is not a pull request
  merged since the tag fails the gate. A released section is read as written.
  It removes
  pull requests labelled `no-changelog` or `dependencies`, uses candidate and
  previous-tag ancestry to seed a timestamp-bounded walk through the pull
  request base/head branch graph, then fails when any remaining number is
  missing from the target section. The branch walk follows only
  same-repository head branches, retains inner pull requests when an
  intermediate branch is squash-merged, including inner merges older than the
  tag timestamp, and does not admit unrelated or same-named fork branches. When
  `wiki/` changed
  since the tag it also requires `--wiki-commit <sha>` and verifies with
  `git ls-remote` that the sha is a branch tip of the GitHub wiki repository.
  Its `Changelog coverage: pass (<N> PRs)` and online-verified `External wiki
  commit: <sha> (branch tip on <remote>)` lines are the evidence the release
  wrap validator requires. `--offline` cannot produce release evidence.

Release body recipe, after the coverage gate passes and the release section
header is final:

```bash
python scripts/render_release_notes.py "## vX.Y.Z - YYYY-MM-DD" > release-notes.md
gh release create vX.Y.Z --title "vX.Y.Z" --generate-notes --notes-file release-notes.md
```

A release tree must hold no fragment other than `changelog.d/README.md`;
`scripts/validate_release_wrap.py` refuses one that does (older tags have no
`changelog.d/` and stay valid).

`render_release_notes.py` prints the section's Highlights and Upgrade notes;
GitHub appends the label-categorized pull request list from
`.github/release.yml`. Check the rendered release for pull requests that landed
in the wrong category and fix the label rather than editing the body by hand.

## Handoff shape

Every substantial agent handoff should be concise and auditable.

Use this shape:

```markdown
## Scope
- Task:
- Branch/commit:
- Intended validation tier:
- Non-goals:

## Changed
- Files changed:
- Behavior changed:
- Docs/tests changed:
- Changelog fragment: (the `changelog.d/<N>.<section>.md` file added, or `no-changelog` and why)

## Verified
- Commands run:
- Results:
- Browser/API/runtime evidence:
- Docker/service health evidence:

## Data/Safety
- Secrets avoided:
- Live data used:
- Scrubbing notes:
- Any local-only assumptions:

## Risks / Open
- Known risks:
- Deferred items:
- Follow-up TODOs:
- Questions for the maintainer:
```

For release work, also update the required release wrap evidence table from
`docs/RELEASE_CHECKLIST.md`.

Do not paste raw logs, raw admin import/export responses, raw history DB rows,
secret config, SSH material, or unrelated local data into handoffs.

## Repo Working Style

- Prefer small bounded chunks.
- Do not commit, push, tag, publish, or restart shared/live stacks unless the
  user explicitly approves that action.
- Preserve accepted UI geometry/rendering work unless the user asks to reopen it
  or a regression requires it.
- Keep saved storage views and live enclosures aligned as peer concepts.
- Keep Storage Fabric read-only and honest about source strength.
- Keep the active issue/PR thread current when sessions get large. Update a
  maintainer-provided local handoff too when one exists.
- Create tracked follow-up issues for intentional deferrals; do not leave
  silent loose ends in local-only notes.
- If a change does not improve operator correctness, supportability, safety, or
  release confidence, question whether it belongs in the current cycle.
