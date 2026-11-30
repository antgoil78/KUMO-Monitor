# TST / AC preparation

TST is the existing `KUMO_TST` environment. It uses the same maintained backend
and frontend as DEV. The preparation stages isolated PostgreSQL configuration and validates the shared
app image in a temporary SPCS job. The running TST application and its existing
weekday schedulers retain ownership until the separate controlled cutover.

## Prepared infrastructure

The PostgreSQL service is RUNNING / READY, with the maintained schema at version 9.
The staged master retains all 22 TST workflows, 52 jobs and 77 dependency records.
All 15 imported schedules are paused. The two enabled source weekday schedules
retain their original UTC expressions for handover. No business workflow plans
have been admitted in PostgreSQL. See the original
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

## DBT project preflight: fix required before cutover

The native SQL validation succeeded. It also demonstrated observation-only
recovery of the original submitted task after the temporary job's missing default
warehouse was corrected. Both temporary native tasks were cleaned up, and five
subsequent idle worker checks issued zero native Snowflake calls.

The DBT validation reached `KUMO_TST.DBT_APP.KUMO_TST` and correctly recorded
FAILED when `dbt parse` failed. Its existing `generateLatestTable.sql` macro sets
`cadence` inside `if isExecuting()`, then uses it outside that guard in
`tags = dbtTagArray + ['snapshot', cadence]`. During parsing the cadence is
undefined, so dbt 2.0.0 rejects the tags for `EDV__PAAR_PAAR_DAILY.sql`.
The detailed error is in query `01c8c23a-030c-1562-0004-a4f208c30eaa`.

A [proposed one-line relocation](../../review/tst-dbt-generateLatestTable-parse-fix.patch)
is prepared for the DBT owner. Local Jinja checks reproduced the failure, validated
parse tags for daily/monthly/yearly/hourly cadences, and compared unchanged rendered
execution SQL/configuration with mocked metadata. These checks do not replace a
full project parse after deployment. See the
[patch review](../../review/tst-dbt-parse-fix-review-20261130.json).

The authoritative project source currently points to Kenneth Mattsson's Snowflake
workspace, outside this repository. The workspace and deployed DBT project have
not been modified. Applying this separate source change requires the user's scope
decision; TST cutover remains pending this fix and full project revalidation.

## Remaining controlled cutover

1. Compare the staged configuration with current Snowflake configuration again,
   resolving any edits since staging. Confirm the image, digest, PostgreSQL DNS,
   service owner, secret and QUERY_WAREHOUSE against the staging receipt.
2. Stop old admissions and drain active/queued old-engine runs. Keep minute
   maintenance and the old master dispatcher suspended.
3. Suspend only the two native weekday schedulers being replaced. Apply the
   prepared app specification with backend execution disabled; verify readiness.
4. Enable only the matching PostgreSQL schedules for LOAD RAW DAILY at
   `0 6 * * 1-5 UTC` and MAINTENANCE - CLEANUP at `0 14 * * 1-5 UTC`. All other
   imported schedules remain paused. Avoid a scheduled fire during handover and
   verify that exactly one scheduler owns each schedule.
5. Activate backend execution, verify the app and schedule next-fire times, then
   observe the first scheduled executions. A rollback must first pause PostgreSQL
   schedules and drain its work before restoring the old app and its two native
   schedulers. The PostgreSQL service and volume are retained throughout.

Do not run `deploy_tst_orchestration.py --apply` for this rollout: it is the older
Snowflake queue-engine cutover and resumes minute maintenance. The new backend
engine needs neither minute maintenance nor a permanent Snowflake dispatcher.
