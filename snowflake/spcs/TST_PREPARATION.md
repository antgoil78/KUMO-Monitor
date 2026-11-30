# TST / AC preparation

TST is the existing `KUMO_TST` environment. It uses the same maintained backend
and frontend as DEV. This preparation adds isolated database infrastructure;
it does not switch the running TST application or its scheduled workflows.

## Prepared infrastructure

The PostgreSQL service is RUNNING / READY and the maintained engine schema is
initialized through version 8. The database contains zero catalogs, runs or
schedules. The TST app specification and existing task states remain unchanged.
Both temporary initialization jobs have been removed. See the
[preparation receipt](../../review/tst-postgres-preparation-20261130.json).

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

## Work required before application cutover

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

The release sequence below remains required; code availability alone is not a
completed cutover.

1. Remove DEV-only feature gates in the shared backend and frontend. Bind native
   task addresses, the command resolver and task-history queries to TST, and add
   tests proving that TST cannot dispatch, inspect or clean up DEV tasks.
2. Make catalog import environment-aware. Import the existing TST master once;
   retain IDs, flags, commands and dependencies. The configuration compile check
   found no unsupported workflows. Do not copy DEV test workflows or execution
   state. Import the 15 saved schedules paused for staging while retaining which
   two source schedules are currently enabled.
3. Define how existing Snowflake execution history remains accessible after the
   PostgreSQL Monitor becomes primary. The new History view currently reads
   PostgreSQL, so an image-only change would hide earlier TST runs from that view.
4. Preserve TST's failure-email behavior. PostgreSQL completion events currently
   do not invoke the existing Snowflake notification rules. Notifications need a
   tested integration before treating this as a feature-equivalent cutover.
5. Validate a disabled-execution app instance against the prepared database, then
   perform controlled SQL/DBT tests. Publish app changes through Git and the normal
   automatic image workflow; use the same image for DEV and TST.
6. At handover, stop new admissions from the old scheduler, finish active runs,
   disable only the two replaced Snowflake schedule tasks, enable their matching
   PostgreSQL schedules once, and preserve their UTC cron expressions. Activate
   execution only after confirming one scheduler owns each schedule.

Do not run `deploy_tst_orchestration.py --apply` for this rollout: it is the older
Snowflake queue-engine cutover and resumes minute maintenance. The new backend
engine needs neither minute maintenance nor a permanent Snowflake dispatcher.
