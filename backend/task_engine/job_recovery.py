"""Explicit, previewed recovery using successes from one failed execution lineage."""
from copy import deepcopy
import uuid

from .dependencies import digest
from .store import Conflict, TERMINAL


def command(job):
    return dict(type=job.get('type','SQL'),**{k:job[k] for k in ('sql','command') if k in job})


def recovery_node(conn,source,snapshot,current,revision):
    original=next(n for n in snapshot['nodes'] if n['key']==source['node_key'])
    shape=lambda n:(n['plan']['mode'],[(j['key'],j.get('enabled',True),j['dependsOn']) for j in n['plan']['jobs']])
    if shape(original)!=shape(current):
        raise Conflict('Job assignments, order, enabled flags or execution mode changed; retry the whole workflow instead')
    attempts=conn.execute('SELECT * FROM kumo_task_engine.attempts WHERE run_id=%s ORDER BY position',(source['run_id'],)).fetchall()
    expected={j['key'] for j in original['plan']['jobs'] if j.get('enabled',True)}-set(original.get('retainedJobs',{}))
    if {a['job_key'] for a in attempts}!=expected:
        raise Conflict('Failed workflow job evidence is incomplete; retry the whole workflow instead')
    if not attempts or not any(a['state']=='FAILED' for a in attempts):
        raise Conflict('Recovery requires confirmed failed job attempts')
    if any(a['state'] not in TERMINAL or a['state']=='CANCELLED' for a in attempts):
        raise Conflict('Unresolved or cancelled jobs cannot be resumed through job recovery')
    successes={a['job_key']:a for a in attempts if a['state']=='SUCCESS'}
    origins={key:dict(planId=str(source['cascade_id']),nodeId=str(source['id']),runId=str(source['run_id']),attemptId=str(a['id']))
             for key,a in successes.items()}
    for key,origin in original.get('retainedJobs',{}).items():
        a=conn.execute('SELECT * FROM kumo_task_engine.attempts WHERE id=%s AND run_id=%s AND job_key=%s',
                       (uuid.UUID(origin['attemptId']),uuid.UUID(origin['runId']),key)).fetchone()
        if not a or a['state']!='SUCCESS':
            raise Conflict('A retained success is no longer available; retry the whole workflow')
        successes[key]=a;origins[key]=deepcopy(origin)
    retained,changed={},[]
    old={j['key']:j for j in original['plan']['jobs']}
    for job in current['plan']['jobs']:
        key=job['key']
        if not job.get('enabled',True):continue
        success=successes.get(key)
        if success:
            if command(success['snapshot'])!=command(job):
                raise Conflict('Previously successful job '+job['name']+' changed its command; retry the whole workflow instead')
            if not success['native_started_at'] or not success['ended_at']:
                raise Conflict('A successful job has incomplete execution evidence; retry the whole workflow')
            retained[key]=dict(origins[key],start=success['native_started_at'].isoformat(),end=success['ended_at'].isoformat(),
                queryId=success['query_id'])
        elif command(old[key])!=command(job):changed.append(dict(key=key,name=job['name']))
    current['retainedJobs']=retained
    current['jobRecovery']=dict(sourcePlanId=str(source['cascade_id']),sourceNodeId=str(source['id']),sourceRunId=str(source['run_id']),
        sourceRevision=snapshot.get('catalogRevision'),commandRevision=revision,changedCommands=changed,
        retainedCount=len(retained),executeCount=sum(j.get('enabled',True) and j['key'] not in retained for j in current['plan']['jobs']))
    return current


def preview_payload(conn,prepared):
    snapshot=prepared['snapshot'];root=prepared['source']['node_key']
    selected={n['key'] for n in snapshot['nodes']};nodes=[]
    for item in snapshot['nodes']:
        rules=item['parents']+snapshot.get('externalParents',{}).get(item['key'],[])
        parents=[]
        for rule in rules:
            parent=dict(rule,name=snapshot['workflowNames'][rule['key']],inPlan=rule['key'] in selected)
            if not parent['inPlan']:
                binding=snapshot.get('externalBindings',{}).get(rule['key'])
                row=conn.execute('''SELECT COALESCE(r.state,n.state) AS state FROM kumo_task_engine.cascade_nodes n
                    LEFT JOIN kumo_task_engine.runs r ON r.id=n.run_id WHERE n.id=%s''',(binding,)).fetchone() if binding else None
                parent['status']=row['state'] if row else 'MISSING'
            parents.append(parent)
        retained=item.get('retainedJobs',{})
        nodes.append(dict(key=item['key'],workflowId=snapshot['workflowIds'][item['key']],name=item['name'],mode=item['plan']['mode'],
            parents=parents,issues=[],jobs=[dict(key=j['key'],name=j.get('name',j['key']),type=j.get('type','SQL'),layer=j.get('layer','GENERAL'),
                action='RETAIN' if j['key'] in retained else 'EXECUTE',retainedFrom=retained.get(j['key']))
                for j in item['plan']['jobs'] if j.get('enabled',True)]))
    return dict(ok=True,rootKey=root,nodes=nodes,omitted=[],includeChildren=True,recovery=snapshot['jobRecovery'],
                configurationRevision=prepared['graph']['revision'],previewToken=digest(snapshot))


def preview(store,cascade_id,node_id):
    from .retries import prepare_retry
    with store.transaction() as conn:
        return preview_payload(conn,prepare_retry(conn,store,uuid.UUID(str(cascade_id)),uuid.UUID(str(node_id)),job_recovery=True))


def recover(store,cascade_id,node_id,actor,body):
    from .retries import prepare_retry,admit_retry
    if not isinstance(body,dict) or set(body)!={'previewToken'} or not isinstance(body['previewToken'],str) or len(body['previewToken'])!=64:
        raise ValueError('Review the recovery preview before starting; supply its previewToken')
    cascade_id,node_id=uuid.UUID(str(cascade_id)),uuid.UUID(str(node_id))
    request_id='recover-jobs:'+str(node_id)
    with store.transaction() as conn:
        previous=conn.execute('SELECT * FROM kumo_task_engine.cascades WHERE request_id=%s',(request_id,)).fetchone()
        if previous:
            snapshot=previous['snapshot']
            if snapshot.get('retryOf')!=dict(cascadeId=str(cascade_id),nodeId=str(node_id)) or snapshot.get('jobRecovery',{}).get('previewToken')!=body['previewToken']:
                raise Conflict('Recovery was already accepted with a different preview; refresh the Monitor')
            from .decisions import record
            record(conn,'dependency-retry','WORKFLOW_JOB_RECOVERY_REUSED',cascade_id=previous['id'],request_id=request_id,actor=actor)
            return dict(ok=True,cascadeId=str(previous['id']),reused=True)
        prepared=prepare_retry(conn,store,cascade_id,node_id,job_recovery=True)
        if digest(prepared['snapshot'])!=body['previewToken']:
            raise Conflict('The recovery plan or configuration changed; refresh the recovery preview')
        prepared['snapshot']['jobRecovery']['previewToken']=body['previewToken']
        return admit_retry(conn,store,prepared,actor,request_id)
