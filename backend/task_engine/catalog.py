"""The complete environment catalog in PostgreSQL, with derived execution capabilities.

Import is explicit. Reads and edits never access Snowflake. Compiled graph nodes
are derived from the master catalog; incompatible definitions remain visible.
"""
from copy import deepcopy
import hashlib
import json
import os
import uuid

from .dependencies import digest,graph_definition,record_revision
from .store import Conflict,normalize
from .commands import enabled as business_enabled

CATALOG_KEY='dev-workflow-catalog'


def local_catalog(raw):
    import orchestration_configuration as schema
    data=deepcopy(raw)
    data.update(schema.normalize_dependencies(data))
    return data


def workflow_key(identity):
    return 'w'+hashlib.sha256(identity.encode()).hexdigest()[:20]


def compile_catalog(body):
    """Keep every definition, compile supported SQL/DBT, explain every exclusion."""
    if set(body)-{'key','name','enabled','catalog','version','nodes','workflowKeys','executionIssues'}:
        raise ValueError('Invalid catalog graph fields')
    raw=body['catalog']
    if not isinstance(raw,dict) or set(raw)!={'workflows','jobs','raw_records'}:
        raise ValueError('A catalog contains workflows, jobs and raw_records')
    data=local_catalog(raw)
    workflows={w['WORKFLOW_ID']:w for w in data['workflows']};jobs={j['JOB_ID']:j for j in data['jobs']}
    if len(workflows)!=len(data['workflows']) or len(jobs)!=len(data['jobs']):
        raise ValueError('Catalog identities must be unique')
    for rows,field in [(data['workflows'],'WORKFLOW_NAME'),(data['jobs'],'JOB_NAME')]:
        if any(not isinstance(r.get(field),str) or not r[field].strip() for r in rows) or len({r[field].strip().casefold() for r in rows})!=len(rows):
            raise ValueError('Workflow and job names must be nonempty and unique')
    from .admission import workflow_rules
    effective_rules=workflow_rules(raw)
    keys={identity:workflow_key(identity) for identity in workflows};issues={identity:[] for identity in workflows};nodes=[]
    for identity,wf in workflows.items():
        reason=issues[identity];rules=[r for r in data['raw_records'] if r.get('WORKFLOW_ID')==identity]
        all_headers=[r for r in rules if not r.get('JOB_ID')]
        headers=effective_rules[identity]
        members=[r for r in rules if r.get('JOB_ID')]
        if identity in data['invalidWorkflows']:reason.append('Resolve invalid or duplicate dependency references')
        if not members:reason.append('No jobs assigned')
        if not all_headers:reason.append('Workflow trigger configuration is missing')
        if wf.get('WAREHOUSE_NAME') and wf['WAREHOUSE_NAME'].upper()!=os.getenv('KUMO_PG_TASK_WAREHOUSE','KUMO_ELT_GEN_1').upper():
            reason.append('The configured warehouse differs from this worker\'s warehouse')
        parents=[]
        if len(headers)>1 and any(not r.get('PARENT_ID') for r in headers):reason.append('Mixed root and parent rules')
        for rule in headers:
            parent=rule.get('PARENT_ID')
            if rule.get('SQL'):reason.append('SQL dependency conditions are not implemented in this worker')
            if rule.get('TRIGGER_TYPE')!=('DEP' if parent else None):reason.append('This trigger type is not implemented in the PostgreSQL worker')
            if parent:
                if parent not in keys:reason.append('Parent workflow is missing')
                else:parents.append(dict(key=keys[parent],success=rule.get('SUCCESS'),warning=rule.get('WARNING'),error=rule.get('ERROR'),allow=rule.get('ALLOW') is not False,parentMustBeNewer=bool(rule.get('PARENT_MUST_BE_NEWER'))))
        ordered=[];remaining=list(members);parent=identity
        while remaining:
            candidates=[r for r in remaining if r.get('PARENT_ID')==parent]
            if len(candidates)!=1:
                reason.append('Job assignments must form one ordered chain');break
            rule=candidates[0];job=jobs.get(rule['JOB_ID'])
            if job is None:reason.append('Assigned job is missing');break
            if job.get('JOB_TYPE') not in (('SQL','DBT') if business_enabled() else ('SQL',)):reason.append(str(job.get('JOB_TYPE') or 'Unknown')+' execution is not enabled in this worker')
            standard_gate = business_enabled() and (rule.get('SUCCESS'),rule.get('WARNING'),rule.get('ERROR')) == (True,False,False)
            if rule.get('ALLOW') is False or rule.get('SQL') or (not standard_gate and any(rule.get(f) is not None for f in ('SUCCESS','WARNING','ERROR'))):
                reason.append('Job dependency gates require additional execution support')
            if any(job.get(f) for f in ('ON_SUCCESS_COMMAND_LINE','ON_WARNING_COMMAND_LINE','ON_ERROR_COMMAND_LINE')):
                reason.append('Job outcome commands require additional execution support')
            content=dict(sql=job.get('SQL_COMMAND'))
            if business_enabled() and job.get('JOB_TYPE') in ('SQL','DBT'):
                from workflow_commands import DBT_PROJECT_TEMPLATE,DBT_TARGET_TEMPLATE
                command=(dict(workflowType='SQL',sqlCommand=job.get('SQL_COMMAND')) if job['JOB_TYPE']=='SQL' else
                    dict(workflowType='DBT',dbtCommand=job.get('DBT_COMMAND'),dbtProjectFqn=job.get('DBT_PROJECT_FQN') or DBT_PROJECT_TEMPLATE,dbtTarget=job.get('DBT_TARGET') or DBT_TARGET_TEMPLATE))
                content=dict(type=job['JOB_TYPE'],command=command)
            ordered.append(dict(key=job['JOB_ID'],name=job['JOB_NAME'],description=job.get('DESCRIPTION') or '',layer=job.get('JOB_LAYER') or 'GENERAL',
                # Business jobs inherit Snowflake's statement timeout. Keep
                # bounded timeouts for the isolated SELECT-only prototype.
                enabled=bool(job.get('IS_ENABLED')),timeoutSeconds=0 if business_enabled() else int(job.get('TIMEOUT_SECONDS') or 60),**content))
            remaining.remove(rule);parent=job['JOB_ID']
        node=dict(key=keys[identity],name=wf['WORKFLOW_NAME'],group=wf.get('WORKFLOW_GROUP') or '',description=wf.get('DESCRIPTION') or '',
            enabled=bool(wf.get('IS_ENABLED')),allow=not headers or bool(headers[0].get('PARENT_ID')) or headers[0].get('ALLOW') is not False,
            plan=dict(mode=wf.get('JOB_EXECUTION_MODE') or 'SEQUENTIAL',jobs=ordered),parents=parents)
        if not reason:
            try:graph_definition(dict(key='validation',name='Validation',nodes=[dict(node,parents=[])]))
            except (ValueError,TypeError) as exc:reason.append(str(exc))
        if not reason:nodes.append(node)
    # Unsupported ancestors cannot be silently omitted from a runnable graph.
    changed=True
    while changed:
        changed=False
        for identity in workflows:
            for r in effective_rules[identity]:
                if (workflows[identity]['IS_ENABLED']
                        and r.get('PARENT_ID') in issues and workflows[r['PARENT_ID']]['IS_ENABLED']
                        and issues[r['PARENT_ID']] and not issues[identity]):
                    issues[identity].append('Parent workflow requires unsupported execution features');changed=True
    supported={keys[i] for i in workflows if not issues[i]}
    compiled_nodes=[n for n in nodes if n['key'] in supported and n['enabled']]
    compiled=graph_definition(dict(key=body['key'],name=body['name'],enabled=body.get('enabled',True),nodes=compiled_nodes)) if compiled_nodes else dict(key=body['key'],name=body['name'],enabled=body.get('enabled',True),nodes=[],version=1)
    return dict(compiled,catalog=deepcopy(raw),workflowKeys=keys,executionIssues={k:list(dict.fromkeys(v)) for k,v in issues.items()})


def read_source():
    import config
    import snowflake_client as sf
    import orchestration_configuration as schema
    from .settings import Settings
    settings=Settings.from_environment()
    with sf.connection_scope(force_service=True):
        config.apply_environment(sf.query_service(
            f"SELECT PARAMETER_KEY,PARAMETER_VALUE,VALUE_TYPE,ACTIVE_FL,IS_SECRET, GET(OBJECT_CONSTRUCT(*), 'PARAMETER_ROLE')::VARCHAR AS PARAMETER_ROLE FROM {config.PARAMETER_STORE} "
            "WHERE INSTANCE_NAME='DEFAULT' AND PARAMETER_GROUP='ENVIRONMENT'",include_context=False))
        if config.ORCHESTRATION_NAMESPACE != settings.metadata_namespace or config.APP_NAMESPACE != settings.namespace:
            raise ValueError('Import source namespace must match the task engine environment')
        data=schema.read_catalog()
    return {key:data[key] for key in ('workflows','jobs','raw_records')}


def master(store):
    with store.connect() as conn:
        store.validate_environment(conn)
        return conn.execute('SELECT * FROM kumo_task_engine.dependency_graphs WHERE key=%s',(CATALOG_KEY,)).fetchone()


def import_catalog(store,raw,actor):
    """Initial promotion only; retain existing PostgreSQL WF1 trial edits."""
    from psycopg.types.json import Jsonb
    raw=json.loads(json.dumps(raw,default=str))
    with store.transaction() as conn:
        if conn.execute('SELECT id FROM kumo_task_engine.dependency_graphs WHERE key=%s',(CATALOG_KEY,)).fetchone():
            raise Conflict('The PostgreSQL catalog is already installed; edit the master instead of re-importing Snowflake')
        trial=conn.execute("SELECT * FROM kumo_task_engine.dependency_graphs WHERE key='wf1-sql-trial'").fetchone()
        if trial:
            if conn.execute("SELECT id FROM kumo_task_engine.cascades WHERE graph_id=%s AND state IN ('QUEUED','RUNNING','UNKNOWN')",(trial['id'],)).fetchone():
                raise Conflict('Finish the active WF1 trial before promoting the complete catalog')
            ids=trial['source'].get('workflows',{})
            for node in trial['definition']['nodes']:
                identity=ids.get(node['key'])
                workflow=next((w for w in raw['workflows'] if w['WORKFLOW_ID']==identity),None)
                if workflow is None:raise ValueError('The WF1 master workflow is missing from the imported catalog')
                workflow.update(WORKFLOW_NAME=node['name'],IS_ENABLED=node['enabled'],JOB_EXECUTION_MODE=node['plan']['mode'])
                for field,target in [('group','WORKFLOW_GROUP'),('description','DESCRIPTION')]:
                    if field in node:workflow[target]=node[field]
                for job in node['plan']['jobs']:
                    target=next((j for j in raw['jobs'] if j['JOB_ID']==job['key']),None)
                    if not target:raise ValueError('The WF1 master SQL job is missing from the imported catalog')
                    target.update(SQL_COMMAND=job['sql'],TIMEOUT_SECONDS=job['timeoutSeconds'])
                    for field,key in [('name','JOB_NAME'),('description','DESCRIPTION'),('layer','JOB_LAYER'),('enabled','IS_ENABLED')]:
                        if field in job:target[key]=job[field]
                raw['raw_records']=[r for r in raw['raw_records'] if r['WORKFLOW_ID']!=identity]
                for rule in node['parents'] or [None]:
                    raw['raw_records'].append(dict(WORKFLOW_ID=identity,JOB_ID=None,PARENT_ID=ids[rule['key']] if rule else None,TRIGGER_TYPE='DEP' if rule else None,
                        SUCCESS=rule['success'] if rule else None,WARNING=rule['warning'] if rule else None,ERROR=rule['error'] if rule else None,SQL=None,
                        ALLOW=rule['allow'] if rule else node['allow'],PARENT_MUST_BE_NEWER=rule['parentMustBeNewer'] if rule else False))
                for index,job in enumerate(node['plan']['jobs']):
                    raw['raw_records'].append(dict(WORKFLOW_ID=identity,JOB_ID=job['key'],PARENT_ID=node['plan']['jobs'][index-1]['key'] if index else identity,
                        TRIGGER_TYPE='DEP',SUCCESS=None,WARNING=None,ERROR=None,SQL=None,ALLOW=True,PARENT_MUST_BE_NEWER=False))
        definition=compile_catalog(dict(key=CATALOG_KEY,name=store.settings.environment+' workflow catalog',enabled=True,catalog=raw))
        row=conn.execute('''INSERT INTO kumo_task_engine.dependency_graphs(id,key,name,enabled,definition,definition_hash,source,created_by,updated_by,configuration_managed)
            VALUES(%s,%s,%s,true,%s,%s,%s,%s,%s,true) RETURNING *''',(uuid.uuid4(),CATALOG_KEY,definition['name'],Jsonb(definition),digest(definition),
            Jsonb(dict(namespace=store.settings.metadata_namespace,scope='Complete workflow and job configuration; schedules copied as paused PostgreSQL intent')),actor,actor)).fetchone()
        record_revision(conn,row)
    return row


class CatalogConfiguration:
    def __init__(self,store):self.store=store

    def graph(self,conn):
        self.store.validate_environment(conn)
        row=conn.execute('SELECT * FROM kumo_task_engine.dependency_graphs WHERE key=%s',(CATALOG_KEY,)).fetchone()
        if not row:raise LookupError('Import the environment workflow catalog first')
        return row

    def payload(self,conn,graph):
        import orchestration_configuration as schema
        result=schema.payload(local_catalog(graph['definition']['catalog']))
        # Source schedules are retained, but never implicitly enabled on import.
        for workflow in result['workflows']:
            workflow['SOURCE_SCHEDULE_ENABLED']=bool(workflow.get('IS_SCHEDULE_ENABLED'))
            workflow['IS_SCHEDULE_ENABLED']=False
        history=conn.execute('SELECT revision,changed_by,changed_at FROM kumo_task_engine.graph_revisions WHERE graph_id=%s ORDER BY revision DESC LIMIT 30',(graph['id'],)).fetchall()
        return dict(result,source='PostgreSQL · '+self.store.settings.environment+' workflow catalog',configurationStore='POSTGRES',catalogScope='ALL',graphId=graph['id'],revision=graph['revision'],revisions=history,
            executionIssues=graph['definition']['executionIssues'])

    def read(self):
        with self.store.connect() as conn:return self.payload(conn,self.graph(conn))

    def recompile(self,actor,expected_revision=None):
        """Apply new engine capabilities to the master, retaining accepted snapshots."""
        from psycopg.types.json import Jsonb
        with self.store.transaction() as conn:
            graph=conn.execute('SELECT * FROM kumo_task_engine.dependency_graphs WHERE key=%s',(CATALOG_KEY,)).fetchone()
            if not graph:return None
            if expected_revision is not None and graph['revision']!=expected_revision:
                raise Conflict('Configuration changed since the capability preview. Preview again before applying.')
            definition=compile_catalog(dict(key=CATALOG_KEY,name=graph['name'],enabled=graph['enabled'],catalog=graph['definition']['catalog']))
            if digest(definition)!=graph['definition_hash']:
                graph=conn.execute('''UPDATE kumo_task_engine.dependency_graphs SET definition=%s,definition_hash=%s,revision=revision+1,
                    updated_by=%s,updated_at=clock_timestamp() WHERE id=%s RETURNING *''',(Jsonb(definition),digest(definition),actor,graph['id'])).fetchone()
                record_revision(conn,graph)
            return graph

    def change(self,body,actor,mutate,before=None):
        from psycopg.types.json import Jsonb
        if not isinstance(body,dict) or type(body.get('revision')) is not int:raise ValueError('Supply the loaded configuration revision')
        with self.store.transaction() as conn:
            graph=self.graph(conn)
            if graph['revision']!=body['revision']:raise Conflict('Configuration changed in another editor. Close this dialog and refresh before saving again.')
            raw=deepcopy(graph['definition']['catalog'])
            if before:before(conn,graph,raw)
            mutate(raw)
            definition=compile_catalog(dict(key=CATALOG_KEY,name=graph['name'],enabled=graph['enabled'],catalog=raw))
            if digest(definition)!=graph['definition_hash']:
                graph=conn.execute('''UPDATE kumo_task_engine.dependency_graphs SET definition=%s,definition_hash=%s,revision=revision+1,
                    updated_by=%s,updated_at=clock_timestamp() WHERE id=%s RETURNING *''',(Jsonb(definition),digest(definition),str(actor)[:256],graph['id'])).fetchone()
                record_revision(conn,graph)
                disabled=[w['WORKFLOW_ID'] for w in definition['catalog']['workflows'] if not w['IS_ENABLED']]
                if disabled:
                    from .schedules import Schedules
                    paused=conn.execute("""UPDATE kumo_task_engine.schedules SET enabled=false,next_fire_at=NULL,revision=revision+1,
                        updated_by=%s,updated_at=clock_timestamp() WHERE enabled AND plan->>'graphId'=%s
                        AND plan->>'workflowId'=ANY(%s) RETURNING *""",(str(actor)[:256],str(graph['id']),disabled)).fetchall()
                    for schedule in paused:Schedules.audit(conn,schedule,'PAUSED',actor,reason='Workflow disabled')
            return self.payload(conn,graph)

    def delete(self,kind,identity,body,actor):
        if not isinstance(body,dict) or set(body)!={'revision'}:
            raise ValueError('Supply only the loaded configuration revision')
        if kind not in ('workflows','jobs'):raise LookupError('Unknown catalog definition')
        field='WORKFLOW_ID' if kind=='workflows' else 'JOB_ID'
        def mutate(raw):
            if not any(row[field]==identity for row in raw[kind]):raise LookupError('Definition not found')
            if kind=='workflows':
                if any(r['WORKFLOW_ID']==identity and r.get('JOB_ID') for r in raw['raw_records']):
                    raise Conflict('Remove all job assignments and save the workflow before deleting it')
                if any((not r.get('JOB_ID') and r['WORKFLOW_ID']==identity and r.get('PARENT_ID')) or r.get('PARENT_ID')==identity
                       for r in raw['raw_records']):
                    raise Conflict('Remove every parent and child workflow dependency before deleting this workflow')
                raw['raw_records']=[r for r in raw['raw_records'] if r['WORKFLOW_ID']!=identity]
            elif any(r.get('JOB_ID')==identity or r.get('PARENT_ID')==identity for r in raw['raw_records']):
                raise Conflict('Remove this job from every workflow and save before deleting it')
            raw[kind]=[row for row in raw[kind] if row[field]!=identity]
        def before(conn,graph,raw):
            from .admission import outstanding
            keys=[workflow_key(identity)] if kind=='workflows' else []
            if outstanding(conn,graph['id'],keys,job_ids=[identity] if kind=='jobs' else [],shared_all=kind=='jobs'):
                raise Conflict('Wait for outstanding executions using this definition to finish before deleting it')
            if kind=='workflows' and conn.execute("""SELECT id FROM kumo_task_engine.schedules
                    WHERE enabled AND plan->>'graphId'=%s AND plan->>'workflowId'=%s LIMIT 1""",
                    (str(graph['id']),identity)).fetchone():
                raise Conflict('Pause this workflow\'s schedules before deleting it')
        return self.change(body,actor,mutate,before=before)

    def create_workflow(self,body,actor):
        identity=str(uuid.uuid4())
        def mutate(raw):
            fields={'revision','workflowName','workflowGroup','description','jobExecutionMode','enabled','entryJobId',
                    'schedule','scheduleTimezone','scheduleEnabled','allowManualTrigger','allowExternalTrigger'}
            if set(body)-fields:raise ValueError('Unknown workflow configuration fields')
            values={}
            for key,limit in [('workflowName',100),('workflowGroup',100),('description',2000)]:
                value=body.get(key,'')
                if not isinstance(value,str) or len(value.strip())>limit or (key=='workflowName' and not value.strip()):
                    raise ValueError(f'{key} must contain '+('1' if key=='workflowName' else '0')+f'–{limit} characters')
                values[key]=value.strip()
            enabled=body.get('enabled',True);manual=body.get('allowManualTrigger',True)
            if type(enabled) is not bool or type(manual) is not bool:raise ValueError('Workflow enabled and manual trigger flags must be boolean')
            mode=body.get('jobExecutionMode','SEQUENTIAL')
            if mode not in ('SEQUENTIAL','PARALLEL'):raise ValueError('Job execution must be SEQUENTIAL or PARALLEL')
            if body.get('schedule') not in (None,'') or body.get('scheduleEnabled',False) is not False:
                raise ValueError('Create workflow schedules from Monitor after saving the workflow')
            if body.get('allowExternalTrigger',False) is not False:raise ValueError('External triggers are not supported')
            timezone=body.get('scheduleTimezone','UTC')
            if not isinstance(timezone,str) or not timezone.strip() or len(timezone)>100:raise ValueError('Supply a schedule timezone')
            raw['workflows'].append(dict(WORKFLOW_ID=identity,WORKFLOW_NAME=values['workflowName'],WORKFLOW_GROUP=values['workflowGroup'],
                DESCRIPTION=values['description'],JOB_EXECUTION_MODE=mode,IS_ENABLED=enabled,ALLOW_MANUAL_TRIGGER=manual,
                ALLOW_EXTERNAL_TRIGGER=False,SCHEDULE=None,SCHEDULE_TIMEZONE=timezone.strip(),IS_SCHEDULE_ENABLED=False,
                CREATED_BY=str(actor)[:256],UPDATED_BY=str(actor)[:256]))
            raw['raw_records'].append(dict(WORKFLOW_ID=identity,JOB_ID=None,PARENT_ID=None,TRIGGER_TYPE=None,
                SUCCESS=None,WARNING=None,ERROR=None,SQL=None,ALLOW=True,PARENT_MUST_BE_NEWER=False))
            entry=body.get('entryJobId')
            if entry not in (None,''):
                if not isinstance(entry,str):raise ValueError('Supply an entry job ID')
                self.assign_jobs(raw,identity,[entry])
        result=self.change(body,actor,mutate)
        return dict(result,workflowId=identity)

    def workflow(self,identity,body,actor):
        def mutate(raw):
            row=next((w for w in raw['workflows'] if w['WORKFLOW_ID']==identity),None)
            if not row:raise LookupError('Workflow not found')
            if body.get('scheduleEnabled') or ('allowExternalTrigger' in body and body['allowExternalTrigger']!=bool(row.get('ALLOW_EXTERNAL_TRIGGER'))) or ('allowManualTrigger' in body and body['allowManualTrigger']!=bool(row.get('ALLOW_MANUAL_TRIGGER',True))):
                raise ValueError('Graph schedules and external/partial triggers are not enabled yet')
            fields={'workflowName':'WORKFLOW_NAME','workflowGroup':'WORKFLOW_GROUP','description':'DESCRIPTION','enabled':'IS_ENABLED','jobExecutionMode':'JOB_EXECUTION_MODE'}
            for key,target in fields.items():
                if key in body:row[target]=body[key]
            if type(row['IS_ENABLED']) is not bool or row['JOB_EXECUTION_MODE'] not in ('SEQUENTIAL','PARALLEL'):raise ValueError('Invalid workflow enabled flag or execution mode')
        return self.change(body,actor,mutate)

    def job(self,identity,body,actor):
        def mutate(raw):
            row=next((j for j in raw['jobs'] if j['JOB_ID']==identity),None)
            if not row:raise LookupError('Job not found')
            restricted=False
            if row.get('JOB_TYPE')=='SQL' and not business_enabled():
                try:
                    normalize(dict(requestId='catalog-validation',jobs=[dict(key=identity,sql=row.get('SQL_COMMAND'),timeoutSeconds=int(row.get('TIMEOUT_SECONDS') or 60))]))
                    restricted=True
                except (ValueError,TypeError):pass
            fields={'jobName':'JOB_NAME','description':'DESCRIPTION','enabled':'IS_ENABLED','jobLayer':'JOB_LAYER','sqlCommand':'SQL_COMMAND','jobType':'JOB_TYPE',
                    'dbtCommand':'DBT_COMMAND','dbtTarget':'DBT_TARGET','dbtWorkspace':'DBT_WORKSPACE','dbtProjectFqn':'DBT_PROJECT_FQN','commandLine':'COMMAND_LINE'}
            for key,target in fields.items():
                if key in body:row[target]=body[key]
            if type(row['IS_ENABLED']) is not bool or row['JOB_TYPE'] not in ('SQL','DBT','COMMAND'):raise ValueError('Invalid job type or enabled flag')
            if 'timeoutSeconds' in body:
                raise ValueError('Job timeouts are managed by Snowflake STATEMENT_TIMEOUT_IN_SECONDS')
            if restricted:
                if row['JOB_TYPE']!='SQL':raise ValueError('Changing a validated SQL job to another execution type requires a later migration')
                normalize(dict(requestId='catalog-validation',jobs=[dict(key=identity,sql=row.get('SQL_COMMAND'),timeoutSeconds=int(row.get('TIMEOUT_SECONDS') or 60))]))
            row['UPDATED_BY']=str(actor)[:256]
        return self.change(body,actor,mutate)

    @staticmethod
    def assign_jobs(raw,identity,ids):
        import orchestration_configuration as schema
        catalog=local_catalog(raw)
        if not any(w['WORKFLOW_ID']==identity for w in raw['workflows']):raise LookupError('Workflow not found')
        if identity in catalog['invalidWorkflows']:raise ValueError('Resolve invalid workflow assignments first')
        if (not isinstance(ids,list) or len(ids)>16 or any(not isinstance(i,str) for i in ids)
                or len(set(ids))!=len(ids)):
            raise ValueError('Supply up to 16 distinct job IDs per workflow')
        known={j['JOB_ID'] for j in raw['jobs']}
        if any(i not in known for i in ids):raise ValueError('Assigned job not found')
        current={r['JOB_ID']:r for r in raw['raw_records'] if r['WORKFLOW_ID']==identity and r.get('JOB_ID')}
        raw['raw_records']=[r for r in raw['raw_records'] if r['WORKFLOW_ID']!=identity or not r.get('JOB_ID') or r['JOB_ID'] in ids]
        for index,job in enumerate(ids):
            row=current.get(job)
            if row is None:
                row=dict(WORKFLOW_ID=identity,JOB_ID=job,TRIGGER_TYPE='DEP',SUCCESS=None,WARNING=None,ERROR=None,
                         SQL=None,ALLOW=True,PARENT_MUST_BE_NEWER=False)
                raw['raw_records'].append(row)
            row['PARENT_ID']=ids[index-1] if index else identity

    def create_job(self,body,actor):
        identity=str(uuid.uuid4())
        def mutate(raw):
            from workflow_commands import DBT_PROJECT_TEMPLATE,DBT_TARGET_TEMPLATE
            fields={'revision','workflowId','jobName','description','jobType','jobLayer','enabled','sqlCommand',
                    'dbtCommand','dbtTarget','dbtWorkspace','dbtProjectFqn','commandLine'}
            if set(body)-fields:raise ValueError('Unknown job configuration fields')
            kind=body.get('jobType','SQL');layer=body.get('jobLayer','GENERAL');enabled=body.get('enabled',True)
            if kind not in ('SQL','DBT') or layer not in ('RAW','SDL','EDV','BDL','GENERAL') or type(enabled) is not bool:
                raise ValueError('Supply a SQL or DBT job, a valid layer and a boolean enabled flag')
            name=body.get('jobName');description=body.get('description','')
            if not isinstance(name,str) or not 1<=len(name.strip())<=100:raise ValueError('Job name must contain 1–100 characters')
            if not isinstance(description,str) or len(description)>2000:raise ValueError('Description must contain at most 2000 characters')
            command=(dict(workflowType='SQL',sqlCommand=body.get('sqlCommand')) if kind=='SQL' else
                     dict(workflowType='DBT',dbtCommand=body.get('dbtCommand'),dbtProjectFqn=body.get('dbtProjectFqn') or DBT_PROJECT_TEMPLATE,
                          dbtTarget=body.get('dbtTarget') or DBT_TARGET_TEMPLATE))
            content=dict(command=command,type=kind) if business_enabled() else dict(sql=body.get('sqlCommand'),type=kind)
            normalize(dict(requestId='new-job-validation',jobs=[dict(key=identity,timeoutSeconds=0 if business_enabled() else 60,**content)]))
            raw['jobs'].append(dict(JOB_ID=identity,JOB_NAME=name.strip(),DESCRIPTION=description.strip(),JOB_TYPE=kind,JOB_LAYER=layer,
                IS_ENABLED=enabled,SQL_COMMAND=command.get('sqlCommand'),DBT_COMMAND=command.get('dbtCommand'),
                DBT_PROJECT_FQN=command.get('dbtProjectFqn'),DBT_TARGET=command.get('dbtTarget'),DBT_WORKSPACE=body.get('dbtWorkspace') or None,
                COMMAND_LINE=None,TIMEOUT_SECONDS=None,CREATED_BY=str(actor)[:256],UPDATED_BY=str(actor)[:256]))
            if 'workflowId' in body and body['workflowId'] is not None:
                workflow=body['workflowId']
                if not isinstance(workflow,str) or not workflow:raise ValueError('Supply a workflow ID')
                import orchestration_configuration as schema
                assigned=[j['JOB_ID'] for j in schema.assignments(local_catalog(raw)) if j['WORKFLOW_ID']==workflow]
                self.assign_jobs(raw,workflow,[*assigned,identity])
        result=self.change(body,actor,mutate)
        return dict(result,jobId=identity)

    def dependencies(self,body,actor):
        def mutate(raw):
            import orchestration_configuration as schema
            catalog=local_catalog(raw);before=schema.configuration_rows(catalog)
            rows=body.get('rows')
            if not isinstance(rows,list):raise ValueError('Supply dependency rows')
            if sorted((r for r in rows if r.get('jobId')),key=lambda r:r['id'])!=sorted((r for r in before if r['jobId']),key=lambda r:r['id']):raise ValueError('Edit job assignments on the Workflow page')
            normalized=schema.validate_rows(rows,catalog);by_id={r['id']:r for r in normalized}
            raw['raw_records']=[dict(WORKFLOW_ID=r['workflowId'],JOB_ID=r['jobId'],
                PARENT_ID=by_id[r['parentId']]['jobId'] or by_id[r['parentId']]['workflowId'] if r['parentId'] else None,
                TRIGGER_TYPE=r['trigger'],SUCCESS=r['success'],WARNING=r['warning'],ERROR=r['error'],SQL=r['sql'] or None,ALLOW=r['allow'],PARENT_MUST_BE_NEWER=r['parentMustBeNewer']) for r in normalized]
        return self.change(body,actor,mutate)

    def orders(self,body,actor):
        def mutate(raw):
            orders=body.get('orders');seen=set()
            if not isinstance(orders,list):raise ValueError('Supply workflow job orders')
            for order in orders:
                if not isinstance(order,dict) or set(order)!={'workflowId','jobIds'} or not isinstance(order['workflowId'],str):
                    raise ValueError('Supply a workflow ID and job IDs for each order')
                identity=order['workflowId']
                if identity in seen:raise ValueError('Supply each workflow only once')
                seen.add(identity)
                self.assign_jobs(raw,identity,order['jobIds'])
        return self.change(body,actor,mutate)
