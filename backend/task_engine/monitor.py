"""PostgreSQL projections for the maintained Monitor, History and Log views."""
from datetime import datetime,timedelta,timezone
import os
import uuid

from .catalog import CatalogConfiguration,local_catalog
from .store import TERMINAL
from .admission import execution_scope,outstanding,busy_message,blocker_message,relationship
from .recovery import recovery_stage

ACTIVE={'QUEUED','RUNNING','UNKNOWN'}
RESULTS=TERMINAL|{'WARNING'}


def now():return datetime.now(timezone.utc)



def task_state(value):
    return 'QUEUED' if value in ('CREATING','SUBMITTING','SUBMITTED','SCHEDULED') else value


def no_result():
    return dict(status='NO RESULT',runId=None,executionId=None,start=None,end=None)


class Monitor:
    def __init__(self,store):self.store=store

    def preview(self,graph_id,workflow_id,include_children=True):
        from .admission import execution_preview
        with self.store.connect() as conn:
            conn.execute('SET TRANSACTION READ ONLY')
            graph=CatalogConfiguration(self.store).graph(conn)
            if str(graph['id'])!=str(uuid.UUID(str(graph_id))):
                raise LookupError('Workflow catalog not found')
            plan=execution_preview(graph['definition'],workflow_id,include_children)
        return dict(ok=True,graphId=str(graph['id']),configurationRevision=graph['revision'],**plan)

    def flow(self):
        import orchestration_configuration as schema
        from .admission import workflow_rules
        with self.store.connect() as conn:
            conn.execute('SET TRANSACTION READ ONLY')
            graph=CatalogConfiguration(self.store).graph(conn)
            raw=graph['definition']['catalog'];catalog=local_catalog(raw)
        enabled={w['WORKFLOW_ID'] for w in raw['workflows'] if w['IS_ENABLED']}
        # Use the same disabled-parent bypass as admission, also for workflows
        # whose execution capabilities currently require operator attention.
        rules=[rule for identity,items in workflow_rules(raw).items() if identity in enabled for rule in items]
        effective=local_catalog(dict(workflows=raw['workflows'],jobs=raw['jobs'],raw_records=rules))
        members=schema.assignments(catalog)
        assignments={(j['WORKFLOW_ID'],j['JOB_ID']):j for j in members}
        jobs=[]
        for job in members:
            if job['WORKFLOW_ID'] not in enabled or not job['JOB_IS_ENABLED']:continue
            parent=job.get('PARENT_JOB_ID');seen=set()
            while parent and parent not in seen:
                seen.add(parent);previous=assignments.get((job['WORKFLOW_ID'],parent))
                if not previous or previous['JOB_IS_ENABLED']:break
                parent=previous.get('PARENT_JOB_ID')
            jobs.append(dict(job,PARENT_JOB_ID=parent))
        return dict(ok=True,source='PostgreSQL · '+self.store.settings.environment+' workflow catalog',configurationStore='POSTGRES',
            graphId=str(graph['id']),configurationRevision=graph['revision'],generatedAt=now(),
            workflows=[w for w in raw['workflows'] if w['WORKFLOW_ID'] in enabled],
            jobs=jobs,
            dependencies=[dict(r,DEPENDENCY_ID=r['WORKFLOW_DEPENDENCY_ID']) for r in effective['records']
                if r.get('PARENT_WORKFLOW_ID') in enabled and r['CHILD_WORKFLOW_ID'] in enabled])

    def records(self,conn,filters=None,latest=False,started=False,node_id=None,workflow_id=None,planning=False,active_plans=False,cascade_id=None):
        clauses=[];params=[];filters=filters or {}
        scheduled_sql="""EXISTS(SELECT 1 FROM kumo_task_engine.schedule_occurrences o JOIN kumo_task_engine.schedules s ON s.id=o.schedule_id
                WHERE o.cascade_id=c.id AND s.plan->>'workflowId'=c.snapshot->'workflowIds'->>n.node_key)"""
        if node_id:clauses.append('n.id=%s');params.append(uuid.UUID(str(node_id)))
        if cascade_id:clauses.append('c.id=%s');params.append(uuid.UUID(str(cascade_id)))
        if workflow_id or filters.get('workflowId'):
            clauses.append("COALESCE(c.snapshot->'workflowIds'->>n.node_key,g.source->'workflows'->>n.node_key,n.node_key)=%s")
            params.append(workflow_id or filters['workflowId'])
        if started:clauses.append('r.started_at IS NOT NULL')
        if started or latest:clauses.append("COALESCE(c.snapshot->>'executionKind','WORKFLOW')<>'JOB_ONLY'")
        if active_plans:clauses.append("c.state IN ('QUEUED','RUNNING','UNKNOWN')")
        if filters.get('start'):
            clauses.extend(['COALESCE(r.started_at,c.created_at)<= %s',"COALESCE(r.ended_at,CASE WHEN c.state IN ('QUEUED','RUNNING','UNKNOWN') THEN clock_timestamp() ELSE c.ended_at END)>= %s"])
            params.extend((datetime.fromisoformat(filters['end']),datetime.fromisoformat(filters['start'])))
        elif filters.get('days'):
            clauses.append("c.created_at>=clock_timestamp()-(%s*interval '1 day')");params.append(filters['days'])
        if filters.get('cursor'):
            from orchestration_history import decode_cursor
            stamp,identity=decode_cursor(filters['cursor'])
            clauses.append('(c.created_at,n.id)<(%s,%s)');params.extend((stamp.replace(tzinfo=timezone.utc),uuid.UUID(identity)))
        if filters.get('status'):
            if filters.get('jobId'):
                clauses.append("""(EXISTS(SELECT 1 FROM kumo_task_engine.attempts a WHERE a.run_id=n.run_id AND a.job_key=%s AND a.state=%s)
                    OR (%s='SUCCESS' AND (snapshot_node.value->'retainedJobs') ? %s))""");params.extend((filters['jobId'],filters['status'],filters['status'],filters['jobId']))
            else:
                clauses.append("""CASE WHEN r.state='RUNNING' AND r.started_at IS NULL THEN 'QUEUED'
                    WHEN r.state IS NULL AND n.state='ADMITTED' THEN 'QUEUED'
                    ELSE COALESCE(r.state,n.state) END=%s""");params.append(filters['status'])
        if filters.get('jobId'):
            clauses.append("EXISTS(SELECT 1 FROM jsonb_array_elements(snapshot_node.value->'plan'->'jobs') j WHERE j->>'key'=%s)");params.append(filters['jobId'])
        if filters.get('search'):
            clauses.append("(snapshot_node.value->>'name' ILIKE %s OR c.requested_by ILIKE %s OR n.id::text ILIKE %s OR EXISTS(SELECT 1 FROM jsonb_array_elements(snapshot_node.value->'plan'->'jobs') j WHERE j->>'name' ILIKE %s))")
            params.extend(['%'+filters['search']+'%']*4)
        sql=f'''SELECT n.*,c.plan_number,c.snapshot,c.graph_revision,c.request_id,c.requested_by,c.created_at AS requested_at,
            c.ended_at AS cascade_ended_at,c.state AS cascade_state,c.cancel_requested,r.state AS actual_state,r.started_at,r.ended_at,
            work.state AS dispatch_state,work.attempts AS dispatch_attempts,work.error AS dispatch_error,
            g.source,CASE WHEN EXISTS(SELECT 1 FROM jsonb_array_elements(n.blockers) b
                WHERE b->>'parent' IS NOT NULL AND b->>'relationship' IS NULL)
                THEN jsonb_build_object('nodes',(SELECT jsonb_agg(jsonb_build_object('key',edge->>'key','parents',edge->'parents'))
                    FROM jsonb_array_elements(g.definition->'nodes') edge)) END AS current_definition,snapshot_node.value AS definition,
            {scheduled_sql} AS scheduled,
            COALESCE(c.snapshot->'workflowIds'->>n.node_key,g.source->'workflows'->>n.node_key,n.node_key) AS workflow_id
            FROM kumo_task_engine.cascade_nodes n JOIN kumo_task_engine.cascades c ON c.id=n.cascade_id
            JOIN kumo_task_engine.dependency_graphs g ON g.id=c.graph_id
            LEFT JOIN kumo_task_engine.dependency_work work ON work.cascade_id=c.id
            LEFT JOIN kumo_task_engine.runs r ON r.id=n.run_id
            JOIN LATERAL jsonb_array_elements(c.snapshot->'nodes') AS snapshot_node(value) ON snapshot_node.value->>'key'=n.node_key'''
        if clauses:sql+=' WHERE '+' AND '.join(clauses)
        if latest or started:
            sort="started_at DESC,id DESC" if started else "(cascade_state IN ('QUEUED','RUNNING','UNKNOWN')) DESC,COALESCE(actual_state IN ('QUEUED','RUNNING','UNKNOWN'),false) DESC,requested_at DESC,id DESC"
            if planning:sort="(cascade_state IN ('QUEUED','RUNNING','UNKNOWN') AND (COALESCE(actual_state IN ('QUEUED','RUNNING','UNKNOWN'),false) OR state='WAITING')) DESC,(state='WAITING') DESC,requested_at DESC,id DESC"
            sql='SELECT * FROM (SELECT v.*,row_number() OVER(PARTITION BY workflow_id ORDER BY '+sort+') AS rank FROM ('+sql+') v) ranked WHERE rank=1'
        elif active_plans or cascade_id:sql+=' ORDER BY c.created_at,c.id,n.id'
        else:sql+=' ORDER BY c.created_at DESC,n.id DESC LIMIT '+str(int(filters.get('limit',100))+1)
        rows=conn.execute(sql,params).fetchall()
        ids=[r['run_id'] for r in rows if r['run_id']]
        execution_groups=list({r['execution_group_id'] for r in rows if not r['run_id']})
        sharing=conn.execute('''SELECT n.execution_group_id,n.run_id,c.id,c.plan_number
            FROM kumo_task_engine.cascade_nodes n JOIN kumo_task_engine.cascades c ON c.id=n.cascade_id
            WHERE n.run_id=ANY(%s) OR (n.execution_group_id=ANY(%s) AND n.run_id IS NULL
                AND n.state='WAITING' AND c.state IN ('QUEUED','RUNNING','UNKNOWN') AND NOT c.cancel_requested)
            ORDER BY c.plan_number''',(ids,execution_groups)).fetchall() if rows else []
        shared_plans={}
        for peer in sharing:
            key=('run',peer['run_id']) if peer['run_id'] else ('planned',peer['execution_group_id'])
            shared_plans.setdefault(key,{})[str(peer['id'])]=dict(id=str(peer['id']),planNumber=peer['plan_number'])
        attempts=conn.execute('SELECT * FROM kumo_task_engine.attempts WHERE run_id=ANY(%s) ORDER BY position',(ids,)).fetchall() if ids else []
        group_ids={r['cascade_id'] for r in rows}
        group_ids.update(uuid.UUID(b['cascadeId']) for r in rows for b in r['blockers'] if b.get('cascadeId'))
        parent_ids={uuid.UUID(binding) for r in rows for binding in r['snapshot'].get('externalBindings',{}).values() if binding}
        siblings=conn.execute('''SELECT n.id,n.cascade_id,n.node_key,n.run_id,n.state,r.state AS actual_state,r.started_at
            FROM kumo_task_engine.cascade_nodes n LEFT JOIN kumo_task_engine.runs r ON r.id=n.run_id
            WHERE n.cascade_id=ANY(%s) OR n.id=ANY(%s)''',(list(group_ids),list(parent_ids))).fetchall() if rows else []
        by_id={str(n['id']):n for n in siblings}
        by_run={str(n['run_id']):n for n in siblings if n['run_id']}
        by_group={(str(n['cascade_id']),n['node_key']):n for n in siblings}
        for row in rows:
            key=('run',row['run_id']) if row['run_id'] else ('planned',row['execution_group_id'])
            peers=list(shared_plans.get(key,{}).values())
            eligible=bool(row['run_id']) or (row['state']=='WAITING' and row['cascade_state'] in ACTIVE and not row['cancel_requested'])
            row['combined_execution']=dict(planCount=len(peers),plans=peers) if eligible and len(peers)>1 else None
            row['attempts']=[a for a in attempts if a['run_id']==row['run_id']]
            row['siblings']={s['node_key']:str(s['id']) for s in siblings if s['cascade_id']==row['cascade_id']}
            row['blocker_nodes'],row['blocker_runs'],row['blocker_groups']=by_id,by_run,by_group
        return rows

    def run(self,row):
        definition=row['definition'];status=row['actual_state'] or row['state']
        if status=='ADMITTED':status='QUEUED'
        # An accepted dependency node is waiting until admitted to native execution.
        # Scheduling and reservations do not mean its prerequisites are satisfied.
        if status=='RUNNING' and not row['started_at']:status='QUEUED'
        root_id=str(row['id']);attempts={a['job_key']:a for a in row['attempts']}
        names=dict(row['snapshot'].get('workflowNames',{}),**{n['key']:n['name'] for n in row['snapshot']['nodes']})
        parent_ids=[row['siblings'][p['key']] for p in definition['parents'] if p['key'] in row['siblings']]
        parent_ids.extend(row['snapshot']['externalBindings'][p['key']] for p in row['snapshot'].get('externalParents',{}).get(row['node_key'],[]) if row['snapshot']['externalBindings'].get(p['key']))
        blockers=[]
        for saved in row['blockers']:
            blocker=dict(saved)
            blocker['overlap']=saved.get('reason')=='Waiting for related execution to complete'
            if blocker.get('parent'):
                key=blocker.get('nodeKey',blocker['parent'])
                if key not in names:key=next((k for k,name in names.items() if name==key),key)
                if not blocker.get('relationship'):
                    relation=relationship(row['snapshot'],row['node_key'],key)
                    if relation=='RELATED':relation=relationship(row['current_definition'],row['node_key'],key)
                    blocker.update(relationship=relation,nodeKey=key)
                binding=(row['snapshot'].get('externalBindings',{}).get(key) or row['siblings'].get(key)) if not blocker['overlap'] else None
                target=(row['blocker_groups'].get((blocker.get('cascadeId'),key)) or row['blocker_nodes'].get(binding)
                    or row['blocker_runs'].get(blocker.get('runId')))
                if target:blocker['cascadeId']=str(target['cascade_id'])
                # Show current native progress, retaining the last admission decision.
                # Terminal decisions and freshness failures remain historical facts.
                if row['state'] in {'WAITING','BLOCKED'} and blocker.get('state')!='STALE_PARENT':
                    if target:
                        state=target['actual_state'] or target['state']
                        if state=='RUNNING' and not target['started_at']:state='QUEUED'
                        blocker.update(state=state,runId=str(target['run_id']) if target['run_id'] else None)
                        if state in TERMINAL|{'BLOCKED'} and blocker.get('reason') in ('Waiting for parent completion','Waiting for related execution to complete','Parent outcome needs review'):
                            blocker['reason']='Plan stopped; parent status updated' if row['state']=='BLOCKED' else 'Awaiting dependency evaluation'
            blockers.append(blocker)
        message='; '.join(dict.fromkeys(blocker_message(b,names) for b in blockers))
        waiting_for=[dict(name=names.get(b['parent'],b['parent']),status=b.get('state'),
            relationship=b.get('relationship','RELATED'),reason=b.get('reason'),
            nodeKey=b.get('nodeKey',b['parent']),runId=b.get('runId'),cascadeId=b.get('cascadeId'),overlap=b['overlap'])
            for b in blockers if b.get('parent')]
        if row['cancel_requested'] and row['cascade_state'] in ACTIVE:message='Cancellation requested; awaiting task confirmation'
        dispatch=dict(state=row['dispatch_state'],attempts=row['dispatch_attempts'] or 0,
            error=row['dispatch_error'],cascadeId=str(row['cascade_id']),
            canRetry=row['dispatch_state']=='ERROR' and row['cascade_state'] in ACTIVE)
        if dispatch['canRetry'] and row['state']=='WAITING':
            message='; '.join(filter(None,[
                f"Dependency dispatch paused after {dispatch['attempts']} attempts. "+(dispatch['error'] or 'Dependency evaluation unavailable'),message]))
        network=[a for a in row['attempts'] if a.get('recovery_kind')=='NETWORK']
        unknown=[a for a in row['attempts'] if a['state']=='UNKNOWN']
        recovery=None
        if network or unknown:
            due=[a['next_check_at'] for a in network if a['next_check_at']]
            recovery=dict(automatic=bool(network),canRecover=any(recovery_stage(a) for a in unknown),
                runId=str(row['run_id']),nextRetryAt=min(due) if due else None,
                attempts=max(a['recovery_checks'] for a in network or unknown))
            if network:
                detail='; '.join(dict.fromkeys((a['cleanup_error'] if a['cleanup_state']=='PENDING' else a['error']) or 'Snowflake connection unavailable' for a in network))
                recovery_message=detail+'; automatic recovery scheduled'
            else:recovery_message='Task recovery paused: '+'; '.join(dict.fromkeys(a['error'] or 'Native outcome needs review' for a in unknown))
            message='; '.join(filter(None,[message,recovery_message]))
        root=dict(runId=root_id,executionId=root_id,planNumber=row['plan_number'],actualRunId=str(row['run_id']) if row['run_id'] else None,
            combinedExecution=row.get('combined_execution'),
            workflowId=row['workflow_id'],workflowName=definition['name'],workflowGroup=definition.get('group',''),
            status=status,start=row['started_at'],end=row['ended_at'] or (row['cascade_ended_at'] if status in TERMINAL|{'BLOCKED'} else None),requestedAt=row['requested_at'],
            requestedBy=row['requested_by'],requestId=row['request_id'],mode=row['snapshot'].get('executionKind','WORKFLOW'),triggerSource='SCHEDULED' if row['scheduled'] else row['snapshot'].get('trigger','POSTGRES'),source='POSTGRES',message=message,
            jobExecutionMode=definition['plan']['mode'],cascadeId=str(row['cascade_id']),graphRevision=row['graph_revision'],
            parentExecutionIds=parent_ids,parentExecutionId=next(iter(parent_ids),None),waitingFor=waiting_for,dispatch=dispatch,recovery=recovery,
            recoveryPlan=dict(cascadeId=str(row['cascade_id']),nodeId=root_id) if row['actual_state']=='FAILED' and not row['cancel_requested'] and row['snapshot'].get('executionKind')!='JOB_ONLY' else None,
            resumedFrom=row['snapshot'].get('resumedFrom',{}).get(row['node_key']),jobRecovery=row['snapshot'].get('jobRecovery'),jobs=[])
        for index,job in enumerate(definition['plan']['jobs']):
            a=attempts.get(job['key']);enabled=job.get('enabled',True)
            state=task_state(a['state']) if a else 'SKIPPED' if not enabled or status in TERMINAL|{'BLOCKED'} else 'PENDING'
            previous=definition['plan']['jobs'][index-1]['key'] if index and definition['plan']['mode']=='SEQUENTIAL' else None
            parent=attempts.get(previous)
            root['jobs'].append(dict(runId=root_id,executionId=str(a['id']) if a else str(uuid.uuid5(row['id'],job['key'])),jobId=job['key'],
                name=job.get('name',job['key']),type=job.get('type','SQL'),layer=job.get('layer','GENERAL'),position=index+1,status=state,selected=enabled,
                start=a['native_started_at'] if a else None,end=a['ended_at'] if a else None,requestedAt=row['requested_at'],
                message=(a['error'] or a['cleanup_error'] or '') if a else 'Disabled in this execution' if not enabled else message,
                queryId=a['query_id'] if a else None,cleanupState=a['cleanup_state'] if a else 'NONE',
                cascadeId=root['cascadeId'],planNumber=root['planNumber'],combinedExecution=root['combinedExecution'],
                parentExecutionId=str(parent['id']) if parent else root_id,source='POSTGRES',mode=root['mode']))
            retained=definition.get('retainedJobs',{}).get(job['key'])
            if retained:
                root['jobs'][-1].update(status='SUCCESS',executionId=retained['attemptId'],runId=retained['nodeId'],
                    start=datetime.fromisoformat(retained['start']),end=datetime.fromisoformat(retained['end']),
                    queryId=retained.get('queryId'),retainedFrom=retained,
                    message='Retained successful result from execution '+retained['nodeId'][:8])
        return root

    def results(self,conn):
        """Latest finished executions; pending/ambiguous attempts never erase results."""
        identity="COALESCE(c.snapshot->'workflowIds'->>n.node_key,g.source->'workflows'->>n.node_key,n.node_key)"
        origin="c.id AS cascade_id,c.plan_number,c.snapshot->>'trigger' AS plan_trigger,c.snapshot->>'requestedWorkflowId' AS requested_workflow_id,c.snapshot->>'executionKind' AS execution_kind"
        joins='''FROM kumo_task_engine.cascade_nodes n
            JOIN kumo_task_engine.cascades c ON c.id=n.cascade_id
            JOIN kumo_task_engine.dependency_graphs g ON g.id=c.graph_id
            JOIN kumo_task_engine.runs r ON r.id=n.run_id'''
        workflows=conn.execute(f'''SELECT DISTINCT ON (workflow_id) {identity} AS workflow_id,
            n.id AS node_id,r.state,r.started_at,r.ended_at,{origin}
            {joins} WHERE r.started_at IS NOT NULL AND r.ended_at IS NOT NULL AND r.state=ANY(%s)
            AND COALESCE(c.snapshot->>'executionKind','WORKFLOW')<>'JOB_ONLY'
            ORDER BY workflow_id,r.ended_at DESC,n.id DESC''',(sorted(RESULTS),)).fetchall()
        jobs=conn.execute(f'''SELECT DISTINCT ON (workflow_id,a.job_key) {identity} AS workflow_id,
            n.id AS node_id,a.id AS attempt_id,a.job_key,a.state,a.native_started_at AS started_at,a.ended_at,{origin}
            {joins} JOIN kumo_task_engine.attempts a ON a.run_id=r.id
            WHERE a.native_started_at IS NOT NULL AND a.ended_at IS NOT NULL AND a.state=ANY(%s)
            ORDER BY workflow_id,a.job_key,a.ended_at DESC,a.id DESC,n.id DESC''',(sorted(RESULTS),)).fetchall()
        def result(row):
            # The plan's manual origin applies only to its requested entry,
            # never to downstream workflows or a newer, unrelated request.
            trigger=(row['plan_trigger'] or 'POSTGRES') if row['requested_workflow_id']==row['workflow_id'] else 'PARENT' if row['requested_workflow_id'] else 'POSTGRES'
            return dict(status=row['state'],runId=str(row['node_id']),executionId=str(row.get('attempt_id',row['node_id'])),
                start=row['started_at'],end=row['ended_at'],triggerSource=trigger,mode=row['execution_kind'] or 'WORKFLOW',
                cascadeId=str(row['cascade_id']),planNumber=row['plan_number'])
        return ({r['workflow_id']:result(r) for r in workflows},
                {(r['workflow_id'],r['job_key']):result(r) for r in jobs})

    def plan_request(self,row):
        """A workflow occurrence stays visible until its entire plan finishes."""
        result=self.run(row)
        result['planStatus']=row['cascade_state']
        result['cancelRequested']=row['cancel_requested'] and result['status'] not in RESULTS
        rules=row['definition']['parents']+row['snapshot'].get('externalParents',{}).get(row['node_key'],[])
        names=dict(row['snapshot'].get('workflowNames',{}),**{n['key']:n['name'] for n in row['snapshot']['nodes']})
        parents=[]
        for rule in rules:
            target=row['blocker_groups'].get((str(row['cascade_id']),rule['key']))
            if not target:
                binding=row['snapshot'].get('externalBindings',{}).get(rule['key'])
                target=row['blocker_nodes'].get(binding)
            state=(target['actual_state'] or target['state']) if target else None
            if state=='ADMITTED' or (state=='RUNNING' and not target['started_at']):state='QUEUED'
            parents.append(dict(name=names.get(rule['key'],rule['key']),status=state))
        entry=row['snapshot'].get('requestedWorkflowId')==row['workflow_id']
        kind=('SCHEDULED' if row['scheduled'] else row['snapshot'].get('trigger','MANUAL') if entry
              else 'PARENT' if rules else row['snapshot'].get('trigger','MANUAL'))
        result['trigger']=dict(kind=kind,parents=parents)
        return result

    def payload(self):
        configuration=CatalogConfiguration(self.store)
        with self.store.connect() as conn:
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            graph=configuration.graph(conn);catalog=configuration.payload(conn,graph)
            records=self.records(conn,latest=True);last=self.records(conn,started=True)
            plans=self.records(conn,latest=True,planning=True)
            plan_records=self.records(conn,active_plans=True)
            workflow_results,job_results=self.results(conn)
            active_nodes=outstanding(conn,graph['id'],list(graph['definition']['workflowKeys'].values()))
            schedules=conn.execute("SELECT * FROM kumo_task_engine.schedules WHERE plan->>'graphId'=%s",(str(graph['id']),)).fetchall()
            workers=conn.execute('SELECT *,EXTRACT(EPOCH FROM clock_timestamp()-last_seen) AS age FROM kumo_task_engine.dependency_workers ORDER BY last_seen DESC LIMIT 1').fetchone()
            # Read every active error group, including ones hidden behind an
            # older running instance in the latest-workflow projection.
            dispatch_errors=conn.execute('''SELECT c.id,c.graph_revision,c.created_at,work.attempts,work.error,
                (SELECT jsonb_agg(node.value->>'name') FROM jsonb_array_elements(c.snapshot->'nodes') node(value)) AS workflow_names
                FROM kumo_task_engine.cascades c JOIN kumo_task_engine.dependency_work work ON work.cascade_id=c.id
                WHERE c.graph_id=%s AND c.state IN ('QUEUED','RUNNING','UNKNOWN') AND work.state='ERROR'
                ORDER BY c.created_at,c.id''',(graph['id'],)).fetchall()
        current={r['workflow_id']:self.run(r) for r in records};previous={r['workflow_id']:self.run(r) for r in last}
        planned={r['workflow_id']:self.run(r) for r in plans}
        requests={}
        for record in plan_records:
            requests.setdefault(record['workflow_id'],[]).append(self.plan_request(record))
        active={r['workflow_id']:str(r['cascade_id']) for r in records if r['cascade_state'] in ACTIVE}
        assignments=catalog['assignments'];rows=[]
        workflow_config={w['WORKFLOW_ID']:w for w in catalog['workflows']}
        from .job_runs import job_node,job_keys
        shared_active={}
        for node in active_nodes:
            item=next(n for n in node['snapshot']['nodes'] if n['key']==node['node_key'])
            for key in job_keys(item):shared_active.setdefault(key,[]).append(node)
        configured_parents={}
        for rule in catalog['rows']:
            if rule['jobId'] or not rule['parentId']:continue
            parent=workflow_config.get(rule['parentId'],{})
            configured_parents.setdefault(rule['workflowId'],[]).append(dict(rule,
                name=parent.get('WORKFLOW_NAME',rule['parentId']),enabled=parent.get('IS_ENABLED',False)))
        for wf in catalog['workflows']:
            identity=wf['WORKFLOW_ID'];scope=execution_scope(graph['definition'],identity);run=current.get(identity)
            own_scope=execution_scope(graph['definition'],identity,False)
            root=run or dict(status='NOT RUN',runId=None,executionId=None,start=None,end=None,requestedAt=None,message='',jobs=[])
            # A request may never execute. Keep its lifecycle separate from the
            # latest actual execution, including jobs, timing, progress and Log.
            execution=previous.get(identity) or dict(status='NO RUN',runId=None,executionId=None,start=None,end=None,requestedAt=None,message='',jobs=[])
            blockers=[n for n in active_nodes if n['node_key'] in scope['relatedKeys']]
            entry=next((n for n in graph['definition']['nodes'] if n['key']==graph['definition']['workflowKeys'][identity]),None)
            if entry:
                blockers+= [n for key in job_keys(entry) for n in shared_active.get(key,[]) if n['snapshot'].get('executionKind')=='JOB_ONLY' and n not in blockers]
            message='; '.join(own_scope['issues']) if own_scope['issues'] else busy_message(blockers,graph['definition'],graph['definition']['workflowKeys'][identity]) if blockers else 'Workflow is disabled' if not wf['IS_ENABLED'] else ''
            if not wf.get('ALLOW_MANUAL_TRIGGER',True):message='Manual execution is disabled'
            jobs=[];saved={j['jobId']:j for j in execution['jobs']}
            members=[a for a in assignments if a['WORKFLOW_ID']==identity]
            for job in members:
                state=saved.get(job['JOB_ID']) or dict(status='NOT SELECTED' if execution['runId'] else 'NO RUN',runId=execution['runId'],start=None,end=None,message='',selected=False)
                old=next((j for j in previous.get(identity,{}).get('jobs',[]) if j['jobId']==job['JOB_ID']),None)
                result=job_results.get((identity,job['JOB_ID']),no_result())
                if result.get('mode')=='JOB_ONLY' and (not state.get('start') or result['end']>=state['start']):
                    state=dict(result,jobId=job['JOB_ID'],selected=True,message='',source='POSTGRES')
                    old=state
                for request in requests.get(identity,[]):
                    if request['mode']=='JOB_ONLY':
                        state=next((j for j in request['jobs'] if j['jobId']==job['JOB_ID']),state)
                try:
                    job_node(graph['definition'],identity,job['JOB_ID'])
                    job_blockers=blockers+[n for n in shared_active.get(job['JOB_ID'],[]) if n not in blockers]
                    job_unavailable=busy_message(job_blockers,graph['definition'],graph['definition']['workflowKeys'][identity]) if job_blockers else ''
                except (ValueError,LookupError) as exc:job_unavailable=str(exc)
                jobs.append(dict(job,run=state,lastRun=old,lastResult=result,progress=None,runOnly=False,
                    canRun=not job_unavailable,runUnavailable=job_unavailable,hasSqlCondition=bool(job.get('SQL_CONDITION'))))
            for job in execution['jobs']:
                if not any(j['JOB_ID']==job['jobId'] for j in jobs):jobs.append(dict(JOB_ID=job['jobId'],JOB_NAME=job['name'],JOB_TYPE=job['type'],JOB_LAYER=job['layer'],JOB_IS_ENABLED=False,run=job,lastRun=job,lastResult=job_results.get((identity,job['jobId']),no_result()),progress=None,runOnly=True))
            counts={s:sum(j['status']==s for j in execution['jobs']) for s in ('SUCCESS','WARNING','FAILED','SKIPPED','CANCELLED')};completed=sum(counts.values());total=len(execution['jobs'])
            schedule=next((s for s in schedules if s['plan'].get('workflowId')==identity),None)
            schedule_fields=dict(IS_SCHEDULE_ENABLED=bool(schedule and schedule['enabled']),SCHEDULE=schedule['cron'] if schedule else wf.get('SCHEDULE'),SCHEDULE_TIMEZONE=schedule['timezone'] if schedule else wf.get('SCHEDULE_TIMEZONE'))
            own=[n for n in active_nodes if n['node_key']==graph['definition']['workflowKeys'][identity]]
            waiting_count=sum(n['state']=='WAITING' and not n['actual_state'] for n in own)
            queued_count=sum(n['actual_state']=='QUEUED' or (n['actual_state']=='RUNNING' and not n['started_at']) for n in own)
            plan=planned.get(identity,root)
            scheduled=bool(schedule and schedule['enabled'] and wf['IS_ENABLED'])
            state=('CANCELLING' if identity in active and next((r['cancel_requested'] for r in records if r['workflow_id']==identity),False)
                else 'NEEDS REVIEW' if any(n['actual_state']=='UNKNOWN' for n in own)
                else 'RUNNING' if any(n['actual_state']=='RUNNING' and n['started_at'] for n in own)
                else 'BLOCKED' if plan.get('dispatch',{}).get('canRetry')
                else 'WAITING' if waiting_count else 'QUEUED' if queued_count
                else 'BLOCKED' if plan['status']=='BLOCKED'
                else 'NEEDS REVIEW' if plan['status']=='UNKNOWN'
                else 'SCHEDULED' if scheduled else 'NO PLAN')
            planning=dict(status=state,waitingCount=waiting_count,queuedCount=queued_count,
                cascadeId=plan.get('cascadeId'),requestId=plan.get('requestId'),requestedAt=plan.get('requestedAt'),
                message=plan.get('message',''),waitingFor=plan.get('waitingFor',[]),scheduled=scheduled,
                nextRun=schedule['next_fire_at'] if scheduled else None,
                stopped=plan['status']=='BLOCKED',dispatch=plan.get('dispatch'),recovery=root.get('recovery'))
            rows.append(dict(dict(wf,**schedule_fields),source='POSTGRES',run=root,execution=execution,lastResult=workflow_results.get(identity,no_result()),planning=planning,requests=requests.get(identity,[]),lastRun=previous.get(identity),jobs=jobs,canRun=not message,runUnavailable=message,
                configuredParents=configured_parents.get(identity,[]),
                canRunWithChildren=not scope['issues'],runWithChildrenUnavailable='; '.join(scope['issues']),
                runScope=scope['workflows'],graphId=str(graph['id']),configurationRevision=graph['revision'],cascadeId=root.get('cascadeId'),
                dispatch=root.get('dispatch'),canCancel=identity in active,cancelRequested=next((r['cancel_requested'] for r in records if r['workflow_id']==identity),False),
                progress=dict(total=total,succeeded=counts['SUCCESS'],warnings=counts['WARNING'],failed=counts['FAILED'],skipped=counts['SKIPPED'],cancelled=counts['CANCELLED'],completed=completed,percent=round(100*completed/total) if total else 0),
                queuedCount=queued_count,waitingCount=waiting_count,
                scheduleAvailable=not scope['issues'],scheduleUnavailable='; '.join(scope['issues']),
                scheduler=dict(state='STARTED' if schedule and schedule['enabled'] else 'SUSPENDED',nextRun=schedule['next_fire_at'] if schedule else None,
                    id=str(schedule['id']) if schedule else None,revision=schedule['revision'] if schedule else None)))
        assigned={a['JOB_ID'] for a in assignments};unassigned=[j for j in catalog['jobs'] if j['JOB_ID'] not in assigned]
        if unassigned:
            rows.append(dict(source='POSTGRES',isUnassigned=True,WORKFLOW_ID='unassigned',WORKFLOW_NAME='Unassigned jobs',WORKFLOW_GROUP='Unassigned jobs',IS_ENABLED=False,IS_SCHEDULE_ENABLED=False,
                execution=dict(status='NO RUN',runId=None,start=None,end=None,message='No workflow assignment'),lastResult=no_result(),planning=dict(status='NO PLAN',waitingCount=0,queuedCount=0,waitingFor=[],scheduled=False),requests=[],
                JOB_EXECUTION_MODE='SEQUENTIAL',run=dict(status='NOT RUN',runId=None,start=None,end=None,message='Assign these jobs to a workflow before execution'),lastRun=None,
                jobs=[dict(j,JOB_IS_ENABLED=j['IS_ENABLED'],JOB_SEQUENCE=i+1,run=dict(status='NOT RUN',runId=None,start=None,end=None,message='No workflow assignment'),lastResult=no_result(),lastRun=None,progress=None,runOnly=True) for i,j in enumerate(unassigned)],
                canRun=False,runUnavailable='These jobs have no workflow assignment',canCancel=False,progress=dict(total=0,succeeded=0,failed=0,skipped=0,percent=0),queuedCount=0,waitingCount=0))
        health='HEALTHY' if workers and workers['age']<=10 and workers['execution_enabled'] else 'DELAYED' if workers and workers['age']<=30 else 'UNAVAILABLE'
        return dict(ok=True,source='POSTGRES',rows=rows,workflowsCount=len(catalog['workflows']),jobsCount=len(catalog['jobs']),unassignedJobs=len(unassigned),
            dispatchErrors=[dict(cascadeId=str(e['id']),graphRevision=e['graph_revision'],requestedAt=e['created_at'],
                workflowNames=e['workflow_names'],attempts=e['attempts'],error=e['error'],canRetry=True) for e in dispatch_errors],
            generatedAt=now(),configurationRevision=graph['revision'],refreshSeconds=2,runsEnabled=os.getenv('KUMO_ORCHESTRATION_RUNS_ENABLED','').lower()=='true',warnings=catalog['warnings'],submissions=[],
            worker=dict(state=health,lastSeen=workers['last_seen'] if workers else None),scheduleMessage='Accepted requests appear as Planned until dependencies permit execution. Imported schedules stay paused until explicitly enabled.')

    def history(self,args):
        from orchestration_history import filters,encode_cursor
        values=filters(args)
        with self.store.connect() as conn:rows=self.records(conn,values)
        more=len(rows)>values['limit'];rows=rows[:values['limit']]
        return dict(ok=True,source='POSTGRES',runs=[self.run(r) for r in rows],generatedAt=now(),
            nextCursor=encode_cursor(dict(REQUESTED_AT=rows[-1]['requested_at'],EXECUTION_ID=str(rows[-1]['id']))) if more else None)

    def log(self,workflow_id,node_id,job_id=None):
        with self.store.connect() as conn:
            rows=self.records(conn,node_id=node_id,workflow_id=workflow_id)
            if not rows:raise LookupError('Execution does not belong to this workflow')
            row=rows[0];root=self.run(row)
            if job_id and not any(j['jobId']==job_id for j in root['jobs']):raise LookupError('Job is not in this execution snapshot')
            events=conn.execute('SELECT * FROM kumo_task_engine.events WHERE run_id=%s ORDER BY sequence',(row['run_id'],)).fetchall() if row['run_id'] else []
        jobs=[j for j in root['jobs'] if not job_id or j['jobId']==job_id]
        kinds={j['type'] for j in jobs}
        workflow_type=next(iter(kinds)) if len(kinds)==1 else 'MIXED'
        contexts=[]
        for job in jobs:
            if not job['start'] and not job['queryId']:
                continue
            origin=job.get('retainedFrom')
            native_run=origin['runId'] if origin else row['run_id']
            if native_run:
                contexts.append(dict(runId=str(native_run),jobId=job['jobId'],name=job['name'],type=job['type'],
                    shared=len(row['definition']['plan']['jobs'])>1))
        return dict(ok=True,source='POSTGRES',runId=str(node_id),snowflakeLogContexts=contexts,
            history=dict(RUN_ID=str(node_id),WORKFLOW_NAME=root['workflowName']+' / '+jobs[0]['name'] if job_id else root['workflowName'],
            WORKFLOW_ID=workflow_id,WORKFLOW_TYPE=workflow_type,STATUS=jobs[0]['status'] if job_id else root['status'],
            REQUESTED_BY=root['requestedBy'],REQUESTED_AT=root['requestedAt'],START_TIME=jobs[0]['start'] if job_id else root['start'],
            END_TIME=jobs[0]['end'] if job_id else root['end'],TRIGGER_SOURCE=root['triggerSource'],ERROR_MESSAGE=jobs[0]['message'] if job_id else root['message']),
            jobExecutions=[dict(JOB_POSITION=j['position'],JOB_ID=j['jobId'],EXECUTION_ID=j['executionId'],JOB_NAME=j['name'],STATUS=j['status'],STARTED_AT=j['start'],ENDED_AT=j['end'],ERROR_MESSAGE=j['message'],QUERY_ID=j['queryId'],TASK_CLEANUP=j['cleanupState']) for j in jobs],
            runLog=[dict(LOG_DTTM=e['created_at'],ORIGIN='PostgreSQL worker',TYPE=e['kind'],MESSAGE=e['facts']) for e in events],modelProgress=[],testProgress=[],warnings={})
