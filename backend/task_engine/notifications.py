"""Completion outbox. Idle checks are PG only; ambiguous sends require review.

Like the old Snowflake notifier, claim before sending and never automatically
resend after a lost reply. Delivery failure cannot change a workflow outcome.
Existing notification rules and recipient groups remain in Snowflake.
"""
import json
import os

from psycopg.types.json import Jsonb


def enabled():
    return os.getenv('KUMO_PG_NOTIFICATIONS_ENABLED', '').lower() == 'true'


def enqueue(conn, run_id, state):
    if not enabled() or state not in ('SUCCESS', 'FAILED', 'CANCELLED'):
        return
    row = conn.execute('''SELECT n.node_key,c.snapshot,r.ended_at FROM kumo_task_engine.cascade_nodes n
        JOIN kumo_task_engine.cascades c ON c.id=n.cascade_id
        JOIN kumo_task_engine.runs r ON r.id=n.run_id WHERE n.run_id=%s''', (run_id,)).fetchone()
    if not row:
        return
    snapshot = row['snapshot']
    if snapshot.get('executionKind') == 'JOB_ONLY':
        return  # A single job does not produce a workflow completion notification.
    identity = snapshot.get('workflowIds', {}).get(row['node_key'])
    if not identity:
        return  # Disposable trials have no business notification rules.
    node = next(n for n in snapshot['nodes'] if n['key'] == row['node_key'])
    jobs = {j['key']: j for j in node['plan']['jobs']}
    failures = conn.execute("""SELECT job_key,state,error,query_id FROM kumo_task_engine.attempts
        WHERE run_id=%s AND state IN ('FAILED','CANCELLED') ORDER BY position""", (run_id,)).fetchall()
    details = dict(workflow_id=identity, workflow_name=node['name'], workflow_group=node.get('group') or '',
        run_id=str(run_id), status=state, ended_at=row['ended_at'].isoformat(),
        run_mode=node['plan']['mode'], trigger_source=snapshot.get('trigger') or 'MANUAL',
        failed_jobs=[dict(JOB_ID=j['job_key'],JOB_NAME=jobs.get(j['job_key'],{}).get('name',j['job_key']),
            STATUS=j['state'],ERROR_MESSAGE=j['error'],QUERY_ID=j['query_id']) for j in failures])
    conn.execute('INSERT INTO kumo_task_engine.notifications(run_id,payload) VALUES(%s,%s) ON CONFLICT DO NOTHING',
                 (run_id, Jsonb(details)))


class SnowflakeEmail:
    def __init__(self, settings):
        self.settings = settings

    def send(self, payload):
        import snowflake_client as sf
        from snowflake.connector import DictCursor
        ns = self.settings.metadata_namespace
        # Explicit namespaces: no app bootstrap or inherited DEV connection context.
        with sf.connection(use_warehouse=False, include_context=False, force_service=True) as conn:
            cur = conn.cursor(DictCursor)
            try:
                cur.execute('USE ROLE '+self.settings.role)
                cur.execute('USE WAREHOUSE '+self.settings.warehouse)
                cur.execute("ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS=45,QUERY_TAG='KUMO_"+
                            self.settings.environment+"_WORKFLOW_NOTIFICATION'")
                cur.execute(f'''SELECT PARAMETER_VALUE FROM {ns}.APPLICATION_PARAMETERS
                    WHERE INSTANCE_NAME='DEFAULT' AND PARAMETER_GROUP='ORCHESTRATION'
                    AND PARAMETER_KEY='NOTIFICATIONS_START_AT' AND ACTIVE_FL AND NOT IS_SECRET
                    AND TRY_TO_TIMESTAMP_NTZ(%s)>=TRY_TO_TIMESTAMP_NTZ(PARAMETER_VALUE)''', (payload['ended_at'],))
                if not cur.fetchall():
                    return dict(status='SKIPPED', reason='BEFORE_ACTIVATION')
                success = payload['status'] in ('SUCCESS', 'WARNING')
                channel = 'SUCCESS' if success else 'FAIL'
                cur.execute(f'''SELECT n.*,g.RECIPIENTS FROM {ns}.WORKFLOW_NOTIFICATIONS n
                    LEFT JOIN {ns}.EMAIL_GROUPS g ON g.GROUP_NAME=n.{channel}_GROUP WHERE n.WORKFLOW_ID=%s''',
                    (payload['workflow_id'],))
                settings = cur.fetchall()
                if not settings:
                    return dict(status='SKIPPED', reason='NOT_CONFIGURED')
                if len(settings) != 1:
                    raise ValueError('Duplicate notification rules or groups')
                rule = settings[0]
                if not rule['ON_'+channel+'_EMAIL']:
                    return dict(status='SKIPPED', reason='DISABLED')
                if not str(rule[channel+'_GROUP'] or '').strip():
                    return dict(status='SKIPPED', reason='NO_GROUP')
                if not str(rule['RECIPIENTS'] or '').strip() or not str(rule['EMAIL_INTEGRATION'] or '').strip():
                    raise ValueError('Notification integration or recipients are missing')
                cur.execute('CALL '+self.settings.namespace+
                    '.SP_SEND_WORKFLOW_EMAIL(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,SYSDATE(),0,PARSE_JSON(%s))',
                    (rule['EMAIL_INTEGRATION'],rule['RECIPIENTS'],rule['ENVIRONMENT'] or self.settings.environment,
                     payload['status'] if success else 'ERROR',payload['run_id'],payload['workflow_group'],None,
                     payload['workflow_name'],'WORKFLOW','WORKFLOW_SUCCESS' if success else 'WORKFLOW_FAILED',json.dumps(payload)))
                row = cur.fetchone()
                if not row or next(iter(row.values())) != 'EMAIL_SENT':
                    raise RuntimeError('Workflow email sender did not acknowledge delivery')
                return dict(status='SENT', group=rule[channel+'_GROUP'])
            finally:
                cur.close()


class Notifier:
    def __init__(self, store, sender=None):
        self.store = store
        self.sender = sender or SnowflakeEmail(store.settings)

    def step(self):
        with self.store.transaction() as conn:
            row = conn.execute("""UPDATE kumo_task_engine.notifications SET state='SENDING',attempted_at=clock_timestamp()
                WHERE run_id=(SELECT run_id FROM kumo_task_engine.notifications WHERE state='PENDING'
                    ORDER BY created_at FOR UPDATE SKIP LOCKED LIMIT 1) RETURNING *""").fetchone()
            if not row:
                return False
            self.store.event(conn,row['run_id'],'NOTIFICATION_SENDING')
        try:
            report = self.sender.send(row['payload'])
            if report.get('status') not in ('SENT','SKIPPED'):
                raise ValueError('Unexpected notification result')
        except Exception as exc:
            # Never store credentials, recipients or connector error text.
            report = dict(status='ERROR',reason=type(exc).__name__,operatorReview=True)
        with self.store.transaction() as conn:
            conn.execute('''UPDATE kumo_task_engine.notifications SET state=%s,report=%s,finished_at=clock_timestamp()
                WHERE run_id=%s AND state='SENDING' ''',(report['status'],Jsonb(report),row['run_id']))
            self.store.event(conn,row['run_id'],'NOTIFICATION_'+report['status'],**report)
        return True
