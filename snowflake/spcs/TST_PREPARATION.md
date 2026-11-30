# TST / AC preparation

TST is the existing `KUMO_TST` environment. It uses the same maintained backend
and frontend as DEV. The PostgreSQL engine handover completed on 30 November
2026 at 16:43 Stockholm time using the published shared image
`build-242-1-3a03515959ec`. The app is RUNNING / READY, execution is enabled,
and the backend scheduler is HEALTHY. See the
[cutover receipt](../../review/tst-engine-cutover-20261130.json).
DBT warning propagation is explicitly deferred by the user;
it is not a gate for this rollout. The standalone parse patch remains with the
owner of the separate DBT repository.

## Prepared infrastructure

The PostgreSQL service is RUNNING / READY, with the maintained schema at version 9.
The staged master retains all 22 TST workflows, 52 jobs and 77 dependency records.
The two weekday schedules are enabled in PostgreSQL with their original UTC
expressions; the other 13 imported schedules remain paused. Their replaced
native Snowflake schedulers are suspended. No business workflow plans were
admitted as part of the handover; the controlled SQL and PAAR build checks are
standalone execution records. See the original
[infrastructure receipt](../../review/tst-postgres-preparation-20261130.json) and
the [application staging receipt](../../review/tst-engine-staging-20261130.json).

## Preflight checks before preparation, 30 November 2026

| Dependency | TST result | Preparation action |
| --- | --- | --- |
| App service | Running on `build-228-1-59e984ae6ba1` | Preserve during preparation |
| Workflow catalog | 22 workflows, 52 jobs; all 22 compile with SQL/DBT enabled | Import TST configuration during staged migration |
| Environment helper | Matches DEV after namespace normalization | Retain |
| Command resolver | Supports DBT full refresh, which live DEV lacks | Retain; copying DEV would remove this capability |
| PostgreSQL service | Missing | Create private `KUMO_TST.MONITOR_APP.KUMO_MONITOR_POSTGRES_SERVICE` |
| PostgreSQL credential | Missing | Provision `KUMO_TST.MONITOR_APP.KUMO_MONITOR_POSTGRES_CREDENTIALS` outside Git |
| Engine schema | Missing | Initialize the maintained PostgreSQL schema and migrations through version 8 |
| Shared pool and repository | Already available to the service owner | Reuse existing resources |
| Weekday schedules | LOAD RAW DAILY at 06:00 UTC; MAINTENANCE - CLEANUP at 14:00 UTC | Leave enabled until a controlled scheduler handover |
| Minute maintenance task | Suspended | Keep suspended |

PostgreSQL uses database `kumo_engine_tst` and a separate persistent 10 GiB block
volume. It shares no database, password, data volume, workflow history or engine
state with DEV. The endpoint is private TCP, not public ingress. The service
uses the already published and tested PostgreSQL image, pinned by digest.
Never drop or replace this service during later app releases.

Render the first-time service definition with the shared renderer:

```bash
python snowflake/spcs/render_postgres_service.py --env TST \
  --image /kumo_shared/monitor_app/monitor_repository/kumo-monitor-postgres:<published-tag> \
  --digest sha256:<verified-digest> --output /tmp/create-tst-postgres.sql
python snowflake/spcs/prepare_postgres_schema.py --env TST \
  --output /tmp/initialize-tst-engine.sql
```

The credential is generated and bound through Snowflake's PASSWORD secret; no
password belongs in SQL files, the service environment, Git or receipts. The
schema initializer runs inside the private SPCS network using the database
service credentials. It checks the database name and refuses an existing engine
schema. Its temporary job reserves 0.05 vCPU to fit alongside the four services
on the existing shared node; the compute pool is not resized. It installs the
current backend's SQL migrations in one transaction,
without importing configuration, executions or schedule intent from DEV.

## Shared app preparation

The shared code now supports DEV/TST task namespaces, environment-fenced catalog
import and paused schedule migration. `migrate_dev_postgres_schedules.py` retains
its existing module name for compatibility; the implementation selects the
environment from `Settings` and supports both environments. The persisted master
catalog key is also unchanged, so existing DEV configuration needs no rename.

History offers **Current engine** and **Earlier Snowflake runs**. The archive is
read explicitly, without starting the Snowflake Monitor poller. Its log/DAG links
retain their original source. No historical execution records are copied.

Migration 009 adds a PostgreSQL completion-notification outbox. Enable
`KUMO_PG_NOTIFICATIONS_ENABLED=true` to enqueue new workflow completions and run
the supervised notifier. It reuses the target environment's existing notification
rules, recipient groups, activation timestamp and `SP_SEND_WORKFLOW_EMAIL`.
Idle notification checks use PostgreSQL only. A delivery error leaves the workflow
outcome unchanged; `ERROR` or interrupted `SENDING` entries require operator review
before any resend because a lost reply can hide a successful email. Reports appear
in the execution event log and `kumo_task_engine.notifications`. Existing completed
runs are not backfilled or emailed. Automated delivery tests mock the sender.

Prepare the existing app specification with `configure_engine.py`, selecting a
published image and verified digest. Execution is disabled by default. This tool
does not deploy, preserves endpoints/caller rights/limits, binds the environment's
secret, and requests the same 0.25 vCPU as the verified DEV app. It never updates
the PostgreSQL service or its volume.

```bash
python snowflake/spcs/configure_engine.py --env TST \
  --specification /tmp/tst-current-specification.json \
  --image <published-shared-app-image> --digest sha256:<verified-digest> \
  --postgres-host kumo-monitor-postgres-service.my3v.svc.spcs.internal \
  --output /tmp/tst-staged-specification.json
```

The candidate is `build-242-1-3a03515959ec`, published automatically after
[PR #24](https://github.com/antgoil78/KUMO-Monitor/pull/24). Validation passed:
616 backend tests (two existing expected failures), 50 frontend unit tests,
the frontend build and 96 browser tests. The staged SPCS app passed readiness,
Monitor, DAG, configuration and legacy-history checks with execution disabled.

Current notification coverage is 21 configured workflows with valid failure-email
rules. `MERC LOAD` already has no notification rule; its behavior is preserved.
Older rules outside the current workflow catalog are not migrated or modified.
No test emails were sent.

The app and temporary native-worker validation jobs must have
`QUERY_WAREHOUSE=KUMO_ELT_GEN_1`. The live TST app already has this service property;
it is preserved separately from the container specification. A temporary check
without that property could submit its SQL task but could not read TASK_HISTORY.
The engine fenced the outcome as UNKNOWN instead of replaying it. Recovery uses
the original submission and task identity, with observation only.

## DBT project preflight: standalone parse differs from build

The native SQL validation succeeded. It also demonstrated observation-only
recovery of the original submitted task after the temporary job's missing default
warehouse was corrected. Both temporary native tasks were cleaned up, and five
subsequent idle worker checks issued zero native Snowflake calls.

The DBT validation reached `KUMO_TST.DBT_APP.KUMO_TST` and correctly recorded
FAILED when `dbt parse` failed. Its existing `generateLatestTable.sql` macro sets
`cadence` inside `if isExecuting()`, then uses it outside that guard in
`tags = dbtTagArray + ['snapshot', cadence]`. During parsing the cadence is
undefined, so dbt 2.0.0 rejects the tags for `EDV__PAAR_PAAR_DAILY.sql`.
The project's helper returns `execute and flags.WHICH in ["build", "run", "test",
"seed", "snapshot", "run-operation"]`, explicitly excluding `parse`.
The detailed error is in query `01c8c23a-030c-1562-0004-a4f208c30eaa`.

This standalone parse failure does not establish that configured builds fail.
On 30 November, the same deployed TST project and dbt 2.0.0 successfully ran
33 configured builds. The PAAR build at 07:18–07:20 Stockholm time successfully
rendered and executed `EDV__PAAR_PAAR_DAILY` (query
`01c8c05a-030c-1532-0004-a4f208bfc3ca`). The earlier assertion that all DBT
execution was blocked pending the patch was too broad. New-engine validation
must exercise a representative configured build rather than use standalone
`dbt parse` as a substitute for business execution.

A [proposed one-line relocation](../../review/tst-dbt-generateLatestTable-parse-fix.patch)
is prepared for the DBT owner. Local Jinja checks reproduced the failure, validated
parse tags for daily/monthly/yearly/hourly cadences, and compared unchanged rendered
execution SQL/configuration with mocked metadata. These checks do not replace a
full project parse after deployment. See the
[patch review](../../review/tst-dbt-parse-fix-review-20261130.json).

The user confirmed that DBT source lives in a separate Git repository. Snowflake
records Kenneth Mattsson's workspace as the last deployment source; Monitor
executes the deployed DBT project object, not that workspace. The DBT repository,
workspace and deployed DEV/TST DBT projects have not been modified. The user
chose to leave this proposed fix to the DBT owner, who should review it in that
repository and deploy through the DBT release process. The parse issue remains
an open, command-specific finding; successful representative execution and the
remaining controlled handover determine Monitor cutover readiness.

### Representative build through the new engine

The configured `PAAR EDV` command, `dbt build -s models/data/EDV/PAAR`, completed
through the candidate SPCS image and new PostgreSQL/native-task worker on
30 November, 16:29–16:32 Stockholm time. Run
`4c6ad7c5-2b61-4eda-9784-070db26ea7c9` used the TST resolver, project and target.
DBT processed 37 models, 26 tests and two hooks, including successful execution
of `EDV__PAAR_PAAR_DAILY`. Its summary was 63 successes and two test warnings.
The temporary native task was cleaned up, the validation job service was
removed, and five subsequent idle checks made zero native Snowflake calls.
The live app, native schedules, PostgreSQL service and persistent volume were
unchanged. All 15 PostgreSQL schedules remain paused. No business workflow plan
or notification email was submitted. The standalone validation intentionally
executed the configured PAAR business models and their DBT hooks.

This check exposed a Monitor outcome gap: the worker maps native `SUCCEEDED`
to `SUCCESS` without consuming DBT warning results. Therefore this run's
PostgreSQL outcome is `SUCCESS` even though DBT reported two test warnings.
Warning-sensitive parent rules cannot yet distinguish that outcome. The
worker, persisted terminal outcomes, workflow aggregation and dependency gates
need warning propagation and focused validation in a future change. The user
explicitly deferred this Monitor fix and requested that cutover proceed. This
is separate from the owner's standalone parse patch, which remains unapplied.

## Controlled handover and rollback

1. Confirm the staged configuration matches current Snowflake configuration
   without reimporting or replacing the PostgreSQL master. Confirm the tested
   image/digest, private PostgreSQL DNS, owner, secret and QUERY_WAREHOUSE.
2. Suspend the two native weekday schedulers, turn off app auto-resume and suspend
   the old app to close admissions. Verify that the old execution queue is idle.
   Keep minute maintenance and the old master dispatcher suspended throughout.
3. Apply the prepared app specification with backend execution disabled, resume
   the app and verify readiness, Monitor, DAG, configuration, History, frontend
   serving and the rejection of legacy orchestration mutations.
4. Enable only the matching PostgreSQL schedules for LOAD RAW DAILY at
   `0 6 * * 1-5 UTC` and MAINTENANCE - CLEANUP at `0 14 * * 1-5 UTC`. All other
   imported schedules remain paused. Avoid a scheduled fire during handover and
   verify that exactly one scheduler owns each schedule.
5. Activate backend execution and restore app auto-resume. Verify the worker and
   scheduler, original endpoint, pinned image and service settings. A standalone
   `SELECT` validates execution and cleanup by the actual deployed app worker.

All five handover steps completed. The public endpoint remains
`https://aoztue-vymkbmw-ov24823.snowflakecomputing.app`. The live worker's SQL
check (`1065c38a-629e-4bd8-9d04-038e6ab9f956`) finished SUCCESS with native
cleanup DONE. All four temporary handover job services were removed. Endpoint,
owner, caller rights, compute pool, QUERY_WAREHOUSE, instance counts and resource
limits were preserved; the app CPU request is 0.25 as prepared. PostgreSQL service
and storage were preserved. DEV and all DBT source/project definitions were
unchanged, and no notification test emails were sent.

The next weekday fires are 1 December 2026 at 06:00 UTC (07:00 Stockholm) and
14:00 UTC (15:00 Stockholm). These future scheduled business runs have not yet
been observed as part of the deployment checks.

A rollback must first pause PostgreSQL schedules, close admissions and drain
its native work before restoring the previous app specification and its two
native weekday schedulers. Restore only those two source schedules, retaining
minute-maintenance/master-dispatcher suspension. The PostgreSQL service,
database, engine history and persistent volume are retained throughout.

Do not run `deploy_tst_orchestration.py --apply` for this rollout: it is the older
Snowflake queue-engine cutover and resumes minute maintenance. The new backend
engine needs neither minute maintenance nor a permanent Snowflake dispatcher.
