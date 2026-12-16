"""Read-only views of accepted plans and their existing PostgreSQL decisions."""
import uuid

from .monitor import ACTIVE, Monitor, now


def page_size(args):
    size = int(args.get('limit', 50))
    if not 1 <= size <= 100:
        raise ValueError('Choose a page size between 1 and 100')
    return size


def summary(row):
    snapshot = row['snapshot']
    entry = next((node for node in snapshot['nodes']
                  if snapshot.get('workflowIds', {}).get(node['key']) == snapshot.get('requestedWorkflowId')), None)
    return dict(id=str(row['id']), planNumber=row['plan_number'], status=row['state'], graphId=str(row['graph_id']),
                configurationRevision=row['graph_revision'], requestedAt=row['created_at'],
                endedAt=row['ended_at'], requestedBy=row['requested_by'], requestId=row['request_id'],
                name=entry['name'] if entry else snapshot.get('name', 'Execution plan'),
                trigger=snapshot.get('trigger', 'POSTGRES'), executionKind=snapshot.get('executionKind','WORKFLOW'),workflowCount=len(snapshot['nodes']),
                active=row['state'] in ACTIVE)


class DecisionMonitor:
    def __init__(self, store):
        self.store = store

    def plans(self, args):
        size = page_size(args)
        state = str(args.get('status') or '').upper()
        search = str(args.get('search') or '').strip()
        if state not in ACTIVE | {'', 'ACTIVE', 'SUCCESS', 'WARNING', 'FAILED', 'SKIPPED', 'CANCELLED'}:
            raise ValueError('Invalid plan status')
        if len(search) > 200:
            raise ValueError('Search must be at most 200 characters')
        clauses, params = [], []
        if state == 'ACTIVE':
            clauses.append('c.state=ANY(%s)'); params.append(sorted(ACTIVE))
        elif state:
            clauses.append('c.state=%s'); params.append(state)
        number=search.lower().removeprefix('plan ').lstrip('#')
        if number.isdecimal():
            clauses.append('c.plan_number::text=%s');params.append(number)
        elif search:
            clauses.append("""(c.id::text ILIKE %s OR c.requested_by ILIKE %s OR EXISTS
                (SELECT 1 FROM jsonb_array_elements(c.snapshot->'nodes') n
                 WHERE n->>'name' ILIKE %s OR n->>'group' ILIKE %s))""")
            params.extend(['%' + search + '%'] * 4)
        if args.get('workflowId'):
            workflow_id = str(uuid.UUID(str(args['workflowId'])))
            clauses.append("""EXISTS (SELECT 1 FROM jsonb_each_text(c.snapshot->'workflowIds') w
                WHERE w.value=%s)""")
            params.append(workflow_id)
        if args.get('before'):
            before = uuid.UUID(str(args['before']))
            clauses.append('''(c.created_at,c.id)<(SELECT created_at,id
                FROM kumo_task_engine.cascades WHERE id=%s)'''); params.append(before)
        where = ' WHERE ' + ' AND '.join(clauses) if clauses else ''
        with self.store.connect() as conn:
            conn.execute('SET TRANSACTION READ ONLY')
            rows = conn.execute('SELECT c.* FROM kumo_task_engine.cascades c' + where +
                                ' ORDER BY c.created_at DESC,c.id DESC LIMIT %s', (*params, size + 1)).fetchall()
        return dict(ok=True, source='POSTGRES', plans=[summary(row) for row in rows[:size]],
                    nextCursor=str(rows[size - 1]['id']) if len(rows) > size else None, generatedAt=now())

    def plan(self, identity):
        identity = uuid.UUID(str(identity))
        monitor = Monitor(self.store)
        with self.store.connect() as conn:
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            row = conn.execute('SELECT * FROM kumo_task_engine.cascades WHERE id=%s', (identity,)).fetchone()
            if not row:
                raise LookupError('Execution plan not found')
            records = monitor.records(conn, cascade_id=identity)
        snapshot = row['snapshot']
        selected = {node['key'] for node in snapshot['nodes']}
        names = dict(snapshot.get('workflowNames', {}), **{n['key']: n['name'] for n in snapshot['nodes']})
        nodes = []
        for record in records:
            run = monitor.run(record)
            definition = record['definition']
            rules = definition['parents'] + snapshot.get('externalParents', {}).get(record['node_key'], [])
            nodes.append(dict(key=record['node_key'], workflowId=record['workflow_id'], name=definition['name'],
                group=definition.get('group', ''), status=run['status'], start=run['start'], end=run['end'],
                combinedExecution=run['combinedExecution'],
                waitingFor=run['waitingFor'], message=run['message'], mode=definition['plan']['mode'],
                jobs=[dict(key=j['jobId'], name=j['name'], type=j['type'], layer=j['layer'],
                           status=j['status'], start=j['start'], end=j['end'],action='RETAIN' if j.get('retainedFrom') else 'EXECUTE',retainedFrom=j.get('retainedFrom')) for j in run['jobs']],
                parents=[dict(rule, name=names.get(rule['key'], rule['key']), inPlan=rule['key'] in selected)
                         for rule in rules], issues=[]))
        root = next((n['key'] for n in nodes if n['workflowId'] == snapshot.get('requestedWorkflowId')), None)
        plan = dict(summary(row), rootKey=root, nodes=nodes, includeChildren=snapshot.get('includeChildren', True),
                    omitted=[dict(key=key, name=names.get(key, key)) for key in snapshot.get('disabledWorkflowKeys', [])],
                    retryOf=snapshot.get('retryOf'), resumedFrom=snapshot.get('resumedFrom', {}),jobRecovery=snapshot.get('jobRecovery'),
                    manualEntryParentsBypassed=snapshot.get('trigger') == 'MANUAL' and 'guards' in snapshot,
                    cancelRequested=row['cancel_requested'])
        return dict(ok=True, source='POSTGRES', plan=plan, generatedAt=now())

    def decisions(self, identity, args):
        identity = uuid.UUID(str(identity))
        size = page_size(args)
        clauses, params = ['cascade_id=%s'], [identity]
        if args.get('before'):
            before = int(args['before'])
            if not 0 < before < 2**63:
                raise ValueError('Invalid decision cursor')
            clauses.append('id<%s'); params.append(before)
        key = str(args.get('workflowKey') or '')
        if len(key) > 200:
            raise ValueError('Invalid workflow key')
        if key:
            clauses.append('(node_key=%s OR node_key IS NULL)'); params.append(key)
        with self.store.connect() as conn:
            conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
            plan = conn.execute('SELECT snapshot FROM kumo_task_engine.cascades WHERE id=%s', (identity,)).fetchone()
            if not plan:
                raise LookupError('Execution plan not found')
            names = dict(plan['snapshot'].get('workflowNames', {}), **{n['key']: n['name'] for n in plan['snapshot']['nodes']})
            rows = conn.execute('SELECT * FROM kumo_task_engine.dependency_decisions WHERE ' +
                                ' AND '.join(clauses) + ' ORDER BY id DESC LIMIT %s', (*params, size + 1)).fetchall()
        return dict(ok=True, source='POSTGRES', decisions=[dict(id=str(row['id']), decidedAt=row['decided_at'],
            component=row['component'], decision=row['decision'], workflowKey=row['node_key'],
            workflowName=names.get(row['node_key'], row['node_key']), runId=str(row['run_id']) if row['run_id'] else None,
            evaluationId=str(row['evaluation_id']) if row['evaluation_id'] else None,
            actor=row['actor'], facts=row['facts']) for row in rows[:size]],
            nextCursor=str(rows[size - 1]['id']) if len(rows) > size else None, generatedAt=now())
