"""Durable admission, short claims, dependency release and outcome-before-drop.

This deliberately small DEV prototype serializes state transitions with one
PostgreSQL transaction lock. No Snowflake call happens inside a transaction.
"""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import re
import uuid

TERMINAL = {'SUCCESS', 'WARNING', 'FAILED', 'CANCELLED', 'SKIPPED'}
NATIVE_ACTIVE = {'SUBMITTING', 'SUBMITTED', 'SCHEDULED', 'RUNNING'}


class Conflict(ValueError):
    pass


class WorkflowBusy(Conflict):
    pass


def normalize(body):
    if not isinstance(body, dict) or set(body)-{'requestId','jobs','mode','workflowKey'}:
        raise ValueError('Use requestId, jobs, optional workflowKey and SEQUENTIAL/PARALLEL mode')
    workflow_key = body.get('workflowKey')
    if workflow_key is not None and (not isinstance(workflow_key,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',workflow_key)):
        raise ValueError('workflowKey must be a simple identifier of at most 64 characters')
    request_id = body.get('requestId')
    jobs, mode = body.get('jobs'), body.get('mode', 'SEQUENTIAL')
    if not isinstance(request_id,str) or not 1 <= len(request_id.strip()) <= 128:
        raise ValueError('A stable requestId of at most 128 characters is required')
    if mode not in ('SEQUENTIAL','PARALLEL') or not isinstance(jobs,list) or not 1 <= len(jobs) <= 16:
        raise ValueError('Use SEQUENTIAL/PARALLEL mode with 1–16 disposable SQL jobs')
    keys=[];normalized=[]
    for index,job in enumerate(jobs):
        if not isinstance(job,dict) or set(job)-{'key','sql','command','type','timeoutSeconds','dependsOn'}:
            raise ValueError('Jobs accept key, sql, timeoutSeconds and dependsOn')
        key=job.get('key',str(index+1));sql=job.get('sql');timeout=job.get('timeoutSeconds',60)
        if not isinstance(key,str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',key) or key in keys:
            raise ValueError('Job keys must be unique simple identifiers')
        # First prototype executes SELECT expressions only, never business tables,
        # CALLs, dbt or DML. One statement, without object/session references.
        command = job.get('command')
        if command is not None:
            from .commands import definition
            command = definition(command)
            if job.get('type', command['workflowType']) != command['workflowType'] or sql is not None:
                raise ValueError('Job type must match its command; supply either sql or command')
        elif job.get('type','SQL') != 'SQL':
            raise ValueError('DBT jobs require a frozen command definition')
        if command is None and (not isinstance(sql,str) or len(sql)>4000 or not re.match(r'^\s*SELECT\s+',sql,re.I)
                or re.search(r';|--|/\*|\*/|\b(FROM|JOIN|INTO|CALL|EXECUTE|USE|ALTER|CREATE|DROP|INSERT|UPDATE|DELETE|COPY|PUT|GET)\b|\$\$',sql,re.I)
                or re.search(r'\b(?:SYSTEM\$(?!WAIT\b)[A-Z_]+|[A-Z_][A-Z0-9_$]*\s*\.)',sql,re.I)):
            raise ValueError('Prototype jobs must be single SELECT expressions without table references; SYSTEM$WAIT is allowed')
        functions=re.findall(r'\b([A-Za-z_][A-Za-z0-9_$]*)\s*\(',sql or '') if command is None else []
        if any(f.upper() not in {'SYSTEM$WAIT','ABS','TO_NUMBER','TRY_TO_NUMBER','TO_VARCHAR','CURRENT_TIMESTAMP'} for f in functions):
            raise ValueError('This function is outside the disposable SQL prototype allowlist')
        limit = 86400 if command is not None else 300
        # Zero lets business tasks use Snowflake's statement timeout instead of
        # a per-job limit; accepted positive-timeout snapshots remain valid.
        minimum = 0 if command is not None else 1
        if isinstance(timeout,bool) or not isinstance(timeout,int) or not minimum <= timeout <= limit:
            raise ValueError(f'Job timeouts must be {minimum}–{limit} seconds')
        deps=job.get('dependsOn',keys[-1:] if mode=='SEQUENTIAL' else [])
        if not isinstance(deps,list) or any(not isinstance(d,str) or d not in keys for d in deps) or len(set(deps))!=len(deps):
            raise ValueError('Dependencies must reference distinct preceding job keys')
        content = dict(command=command,type=command['workflowType']) if command is not None else dict(sql=sql.strip())
        normalized.append(dict(key=key,timeoutSeconds=timeout,dependsOn=deps,**content))
        keys.append(key)
    definition=dict(mode=mode,jobs=normalized,version=1)
    if workflow_key is not None:definition['workflowKey']=workflow_key
    return request_id.strip(),definition


class Store:
    def __init__(self,settings):
        self.settings=settings

    def connect(self):
        import psycopg
        from psycopg.rows import dict_row
        conn = psycopg.connect(self.settings.dsn,row_factory=dict_row,connect_timeout=5,
                               options='-c statement_timeout=10000 -c timezone=UTC')
        expected = 'kumo_engine_'+self.settings.environment.lower()
        if conn.info.dbname in ('kumo_engine_dev','kumo_engine_tst') and conn.info.dbname != expected:
            conn.close()
            raise PermissionError('PostgreSQL database belongs to a different environment')
        return conn

    def initialize(self):
        with self.connect() as conn:
            conn.execute('SELECT pg_advisory_xact_lock(671928341)')
            conn.execute(Path(__file__).with_name('schema.sql').read_text())
            for path in sorted(Path(__file__).with_name('migrations').glob('*.sql')):
                version=int(path.name.split('_',1)[0])
                if not conn.execute('SELECT version FROM kumo_task_engine.schema_version WHERE version=%s',(version,)).fetchone():
                    conn.execute(path.read_text())
            self.validate_environment(conn)

    @contextmanager
    def transaction(self):
        with self.connect() as conn:
            conn.execute('SELECT pg_advisory_xact_lock(671928341)')
            self.validate_environment(conn)
            yield conn

    def validate_environment(self, conn):
        rows = conn.execute("SELECT source->>'namespace' AS namespace FROM kumo_task_engine.dependency_graphs WHERE source->>'namespace' IS NOT NULL").fetchall()
        if any(row['namespace'] != self.settings.metadata_namespace for row in rows):
            raise PermissionError('PostgreSQL catalog belongs to a different environment')

    @staticmethod
    def event(conn,run_id,kind,attempt_id=None,**facts):
        from psycopg.types.json import Jsonb
        conn.execute('INSERT INTO kumo_task_engine.events(run_id,attempt_id,kind,facts) VALUES(%s,%s,%s,%s)',
                     (run_id,attempt_id,kind,Jsonb(facts)))

    def submit(self,body,actor):
        with self.transaction() as conn:
            return self.submit_in_transaction(conn,body,actor)

    def submit_in_transaction(self,conn,body,actor,*,dependency_admission=False):
        """Caller holds the admission transaction; schedules advance atomically."""
        from psycopg.types.json import Jsonb
        request_id,definition=normalize(body)
        digest=hashlib.sha256(json.dumps(definition,sort_keys=True).encode()).hexdigest()
        previous=conn.execute('SELECT * FROM kumo_task_engine.runs WHERE request_id=%s',(request_id,)).fetchone()
        if previous:
            if previous['definition_hash']!=digest:raise Conflict('requestId already belongs to a different frozen plan')
            return dict(ok=True,runId=str(previous['id']),status=previous['state'],reused=True)
        workflow_key=definition.get('workflowKey')
        if workflow_key and workflow_key.startswith('dep-') and not dependency_admission:
            raise ValueError('Dependency workflow keys must be admitted through their graph')
        if workflow_key and conn.execute("SELECT id FROM kumo_task_engine.runs WHERE workflow_key=%s AND state IN ('QUEUED','RUNNING','UNKNOWN') LIMIT 1",(workflow_key,)).fetchone():
            raise WorkflowBusy('A run is already outstanding for this trial workflow')
        run_id=uuid.uuid4()
        conn.execute("INSERT INTO kumo_task_engine.runs(id,request_id,definition,definition_hash,requested_by,state,workflow_key) VALUES(%s,%s,%s,%s,%s,'QUEUED',%s)",
                     (run_id,request_id,Jsonb(definition),digest,str(actor)[:256],workflow_key))
        for position,job in enumerate(definition['jobs']):
            attempt=uuid.uuid4();address=self.settings.namespace+'.TMP_PG_ORCH_'+attempt.hex.upper()
            conn.execute("INSERT INTO kumo_task_engine.attempts(id,run_id,job_key,position,snapshot,depends_on,state,task_fqn) VALUES(%s,%s,%s,%s,%s,%s,'QUEUED',%s)",
                         (attempt,run_id,job['key'],position,Jsonb(job),job['dependsOn'],address))
        self.event(conn,run_id,'ADMITTED')
        return dict(ok=True,runId=str(run_id),status='QUEUED',reused=False)

    def read(self,run_id):
        run_id=uuid.UUID(str(run_id))
        with self.connect() as conn:
            run=conn.execute('SELECT * FROM kumo_task_engine.runs WHERE id=%s',(run_id,)).fetchone()
            if not run:raise LookupError('Prototype run not found')
            jobs=conn.execute('SELECT * FROM kumo_task_engine.attempts WHERE run_id=%s ORDER BY position',(run_id,)).fetchall()
            events=conn.execute('SELECT sequence,kind,attempt_id,facts,created_at FROM kumo_task_engine.events WHERE run_id=%s ORDER BY sequence',(run_id,)).fetchall()
        return dict(ok=True,run=run,jobs=jobs,events=events)

    def status(self):
        with self.connect() as conn:
            counts=conn.execute('SELECT state,count(*) AS count FROM kumo_task_engine.attempts GROUP BY state').fetchall()
            cleanup=conn.execute("SELECT count(*) AS count FROM kumo_task_engine.attempts WHERE cleanup_state IN ('PENDING','ERROR')").fetchone()['count']
            retrying=conn.execute("SELECT count(*) AS count FROM kumo_task_engine.attempts WHERE cleanup_state='PENDING'").fetchone()['count']
            runs=conn.execute('SELECT id,state,request_id,created_at,ended_at FROM kumo_task_engine.runs ORDER BY created_at DESC LIMIT 30').fetchall()
            catalog=conn.execute("SELECT EXISTS(SELECT 1 FROM kumo_task_engine.dependency_graphs WHERE key='dev-workflow-catalog') AS installed").fetchone()['installed']
        return dict(ok=True,mode='POSTGRES_TASK_PROTOTYPE',environment=self.settings.environment,counts={r['state']:r['count'] for r in counts},cleanupPending=cleanup,cleanupRetrying=retrying,runs=runs,catalogInstalled=catalog)

    def cancel(self,run_id):
        run_id=uuid.UUID(str(run_id))
        with self.transaction() as conn:
            self.cancel_in_transaction(conn,run_id)
        return self.read(run_id)

    def cancel_in_transaction(self,conn,run_id):
        if not conn.execute('SELECT id FROM kumo_task_engine.runs WHERE id=%s',(run_id,)).fetchone():raise LookupError('Prototype run not found')
        conn.execute('UPDATE kumo_task_engine.runs SET cancel_requested=true WHERE id=%s',(run_id,))
        conn.execute("UPDATE kumo_task_engine.attempts SET state='CANCELLED',ended_at=clock_timestamp(),next_check_at=NULL WHERE run_id=%s AND state='QUEUED'",(run_id,))
        conn.execute("UPDATE kumo_task_engine.attempts SET next_check_at=clock_timestamp() WHERE run_id=%s AND state IN ('CREATING','SUBMITTING','SUBMITTED','SCHEDULED','RUNNING')",(run_id,))
        self.event(conn,run_id,'CANCEL_REQUESTED')
        self.refresh(conn,run_id)

    def recover(self,run_id,actor):
        from .recovery import recovery_stage
        run_id=uuid.UUID(str(run_id))
        with self.transaction() as conn:
            if not conn.execute('SELECT id FROM kumo_task_engine.runs WHERE id=%s',(run_id,)).fetchone():
                raise LookupError('Run not found')
            jobs=conn.execute('''SELECT *,lease_until>clock_timestamp() AS leased FROM kumo_task_engine.attempts
                WHERE run_id=%s AND state='UNKNOWN' FOR UPDATE''',(run_id,)).fetchall()
            recoverable=[(job,recovery_stage(job)) for job in jobs if recovery_stage(job) and not job['leased']]
            if not recoverable:raise Conflict('No safely recoverable attempts; task identity or outcome needs operator review')
            for job,stage in recoverable:
                conn.execute('''UPDATE kumo_task_engine.attempts SET state=%s,error=NULL,recovery_checks=0,
                    recovery_kind=NULL,recovery_started_at=NULL,next_check_at=clock_timestamp(),lease_owner=NULL,lease_until=NULL
                    WHERE id=%s''',(stage,job['id']))
                self.event(conn,run_id,'NATIVE_RECOVERY_REQUESTED',job['id'],actor=actor,stage=stage,
                    observationOnly=stage=='SUBMITTING')
                self.recovery_decision(conn,run_id,'NATIVE_RECOVERY_REQUESTED',actor=actor,
                    attemptId=job['id'],stage=stage,observationOnly=stage=='SUBMITTING')
            self.refresh(conn,run_id)
            self.queue_dependency_work(conn,run_id,reason='NATIVE_RECOVERY_REQUESTED')
        return dict(ok=True,runId=str(run_id),recoveredAttempts=len(recoverable))

    @staticmethod
    def recovery_decision(conn,run_id,decision,*,actor=None,**facts):
        from .decisions import record
        nodes=conn.execute('''SELECT n.cascade_id,n.node_key,c.graph_id,c.graph_revision FROM kumo_task_engine.cascade_nodes n
            JOIN kumo_task_engine.cascades c ON c.id=n.cascade_id WHERE n.run_id=%s''',(run_id,)).fetchall()
        for node in nodes or [{}]:
            record(conn,'native-recovery',decision,run_id=run_id,actor=actor,**node,**facts)

    def refresh(self,conn,run_id):
        run=conn.execute('SELECT * FROM kumo_task_engine.runs WHERE id=%s',(run_id,)).fetchone()
        states=[r['state'] for r in conn.execute('SELECT state FROM kumo_task_engine.attempts WHERE run_id=%s',(run_id,)).fetchall()]
        conn.execute('''UPDATE kumo_task_engine.runs SET started_at=COALESCE(started_at,
            (SELECT MIN(native_started_at) FROM kumo_task_engine.attempts WHERE run_id=%s)) WHERE id=%s''',(run_id,run_id))
        if all(s in TERMINAL for s in states):
            state='FAILED' if 'FAILED' in states else 'CANCELLED' if 'CANCELLED' in states else 'SKIPPED' if all(s=='SKIPPED' for s in states) else 'WARNING' if 'WARNING' in states else 'SUCCESS'
            conn.execute('''UPDATE kumo_task_engine.runs SET state=%s,ended_at=COALESCE(ended_at,
                (SELECT MAX(ended_at) FROM kumo_task_engine.attempts WHERE run_id=%s),clock_timestamp()) WHERE id=%s''',(state,run_id,run_id))
            if not run['terminal_event_written']:
                self.event(conn,run_id,'FINISHED',state=state)
                conn.execute('UPDATE kumo_task_engine.runs SET terminal_event_written=true WHERE id=%s',(run_id,))
                self.queue_dependency_work(conn,run_id)
                from .notifications import enqueue
                enqueue(conn,run_id,state)
        else:
            state='UNKNOWN' if 'UNKNOWN' in states else 'QUEUED' if all(s=='QUEUED' for s in states) else 'RUNNING'
            conn.execute('UPDATE kumo_task_engine.runs SET state=%s WHERE id=%s',(state,run_id))
            if state=='UNKNOWN' and run['state']!='UNKNOWN':self.queue_dependency_work(conn,run_id)

    @staticmethod
    def queue_dependency_work(conn,run_id,reason='NATIVE_OUTCOME_RECORDED'):
        from .decisions import record
        # This outbox update commits with the outcome. No external dispatch can
        # fail or change a successful parent's workload result.
        awakened=conn.execute('''INSERT INTO kumo_task_engine.dependency_work(cascade_id)
            SELECT DISTINCT waiting.id FROM kumo_task_engine.cascade_nodes n
            JOIN kumo_task_engine.cascades origin ON origin.id=n.cascade_id
            JOIN kumo_task_engine.cascades waiting ON waiting.graph_id=origin.graph_id
            WHERE n.run_id=%s AND waiting.state IN ('QUEUED','RUNNING','UNKNOWN')
            ON CONFLICT(cascade_id) DO UPDATE SET state='PENDING',next_check_at=clock_timestamp(),attempts=0,error=NULL
            RETURNING cascade_id''',(run_id,)).fetchall()
        for group in awakened:
            record(conn,'dependency','EVALUATION_ENQUEUED',cascade_id=group['cascade_id'],
                run_id=run_id,reason=reason)

    def claim(self,owner,phase='ALL'):
        phases={
            'ALL':'TRUE',
            'SUBMIT':"a.state IN ('QUEUED','CREATING') AND a.cleanup_state<>'PENDING'",
            'OBSERVE':"a.state IN ('SUBMITTING','SUBMITTED','SCHEDULED','RUNNING') AND a.cleanup_state<>'PENDING'",
            'CLEANUP':"a.cleanup_state='PENDING'",
        }
        if phase not in phases:raise ValueError('Unknown native worker phase')
        with self.transaction() as conn:
            # Cascade failures through this small immutable DAG without querying Snowflake.
            for _ in range(16):
                skipped=conn.execute("UPDATE kumo_task_engine.attempts a SET state='SKIPPED',ended_at=clock_timestamp(),next_check_at=NULL,error='Dependency did not succeed' WHERE a.state='QUEUED' AND EXISTS (SELECT 1 FROM kumo_task_engine.attempts p WHERE p.run_id=a.run_id AND p.job_key=ANY(a.depends_on) AND p.state IN ('FAILED','CANCELLED','SKIPPED')) RETURNING run_id").fetchall()
                for run in {r['run_id'] for r in skipped}:self.refresh(conn,run)
                if not skipped:break
            job=conn.execute("""SELECT a.*,r.cancel_requested FROM kumo_task_engine.attempts a
                JOIN kumo_task_engine.runs r ON r.id=a.run_id
                WHERE (a.lease_until IS NULL OR a.lease_until<clock_timestamp())
                AND ("""+phases[phase]+""")
                AND a.next_check_at<=clock_timestamp()
                AND ((a.state='QUEUED' AND NOT r.cancel_requested AND NOT EXISTS (
                    SELECT 1 FROM kumo_task_engine.attempts p WHERE p.run_id=a.run_id AND p.job_key=ANY(a.depends_on) AND p.state NOT IN ('SUCCESS','WARNING')))
                    OR a.state IN ('CREATING','SUBMITTING','SUBMITTED','SCHEDULED','RUNNING')
                    OR a.cleanup_state='PENDING')
                ORDER BY (r.cancel_requested AND a.state IN ('CREATING','SUBMITTING','SUBMITTED','SCHEDULED','RUNNING')) DESC,
                    (a.cleanup_state='PENDING') DESC,a.next_check_at,a.position
                LIMIT 1 FOR UPDATE OF a SKIP LOCKED""").fetchone()
            if not job:return None
            state='CREATING' if job['state']=='QUEUED' else job['state']
            conn.execute("UPDATE kumo_task_engine.attempts SET state=%s,lease_owner=%s,lease_until=clock_timestamp()+(%s*interval '1 second') WHERE id=%s",(state,owner,self.settings.lease_seconds,job['id']))
            job.update(state=state,lease_owner=owner)
            self.refresh(conn,job['run_id'])
            return job

    def update(self,job,owner,**changes):
        allowed={'state','task_id','native_group_id','native_attempt','query_id','submit_started_at','native_started_at','observed_at','ended_at','error','recovery_checks','next_check_at','cleanup_state','cleanup_attempts','cleanup_error','recovery_kind','recovery_started_at'}
        if not changes or set(changes)-allowed:raise ValueError('Invalid attempt update')
        with self.transaction() as conn:
            row=conn.execute('SELECT * FROM kumo_task_engine.attempts WHERE id=%s AND lease_owner=%s AND lease_until>clock_timestamp() FOR UPDATE',(job['id'],owner)).fetchone()
            if not row:raise Conflict('Worker lease was lost; stop acting on this attempt')
            if row['state'] in TERMINAL and changes.get('state',row['state'])!=row['state']:raise Conflict('A terminal outcome cannot change')
            sql='UPDATE kumo_task_engine.attempts SET '+','.join(k+'=%s' for k in changes)+' WHERE id=%s'
            conn.execute(sql,(*changes.values(),job['id']))
            if 'state' in changes and changes['state']!=row['state']:
                self.event(conn,row['run_id'],'ATTEMPT_STATE',job['id'],state=changes['state'])
            if changes.get('recovery_kind')=='NETWORK':
                facts=dict(attemptId=job['id'],stage='CLEANUP' if row['cleanup_state']=='PENDING' else row['state'],
                    checks=changes['recovery_checks'],nextRetryAt=changes['next_check_at'],
                    reason=changes.get('cleanup_error') or changes.get('error'))
                self.event(conn,row['run_id'],'NATIVE_CONNECTION_RETRY',job['id'],stage=facts['stage'],checks=facts['checks'],nextRetryAt=str(facts['nextRetryAt']))
                self.recovery_decision(conn,row['run_id'],'NATIVE_CONNECTION_RETRY',actor=str(owner),**facts)
            elif row['recovery_kind']=='NETWORK' and 'recovery_kind' in changes:
                self.event(conn,row['run_id'],'NATIVE_CONNECTION_RESTORED',job['id'])
                self.recovery_decision(conn,row['run_id'],'NATIVE_CONNECTION_RESTORED',actor=str(owner),attemptId=job['id'])
            self.refresh(conn,row['run_id'])
        job.update(changes)

    def verify_lease(self,job,owner):
        with self.connect() as conn:
            row=conn.execute('SELECT r.cancel_requested FROM kumo_task_engine.attempts a JOIN kumo_task_engine.runs r ON r.id=a.run_id WHERE a.id=%s AND a.lease_owner=%s AND a.lease_until>clock_timestamp()',(job['id'],owner)).fetchone()
            if not row:raise Conflict('Worker lease expired')
            return row

    def release(self,job,owner):
        with self.connect() as conn:
            conn.execute('UPDATE kumo_task_engine.attempts SET lease_owner=NULL,lease_until=NULL WHERE id=%s AND lease_owner=%s',(job['id'],owner))
