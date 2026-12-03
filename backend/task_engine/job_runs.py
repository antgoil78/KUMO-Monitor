"""Configured single-job snapshots, isolated from workflow outcomes."""
from copy import deepcopy


def job_node(definition, workflow_id, job_id):
    from .catalog import compile_catalog
    catalog = definition['catalog']
    workflow = next((w for w in catalog['workflows'] if w['WORKFLOW_ID'] == workflow_id), None)
    if not workflow:
        raise LookupError('Workflow is not in the PostgreSQL catalog')
    if not workflow['IS_ENABLED'] or not workflow.get('ALLOW_MANUAL_TRIGGER', True):
        raise ValueError('Workflow is disabled or manual execution is not allowed')
    job = next((j for j in catalog['jobs'] if j['JOB_ID'] == job_id), None)
    if not job or not any(r.get('WORKFLOW_ID') == workflow_id and r.get('JOB_ID') == job_id for r in catalog['raw_records']):
        raise LookupError('Job is not assigned to this workflow')
    if not job['IS_ENABLED']:
        raise ValueError('Job is disabled')
    # Validate the selected command using the normal compiler. Job-only runs
    # deliberately bypass trigger rules and earlier jobs, never command checks.
    raw = dict(workflows=[deepcopy(workflow)], jobs=[deepcopy(job)], raw_records=[
        dict(WORKFLOW_ID=workflow_id, JOB_ID=None, PARENT_ID=None, TRIGGER_TYPE=None, ALLOW=True),
        dict(WORKFLOW_ID=workflow_id, JOB_ID=job_id, PARENT_ID=workflow_id, TRIGGER_TYPE='DEP', ALLOW=True)])
    compiled = compile_catalog(dict(key='job-only', name='Job only', catalog=raw))
    issues = compiled['executionIssues'][workflow_id]
    if issues:
        raise ValueError('; '.join(issues))
    return compiled['nodes'][0]


def job_keys(node):
    return [j['key'] for j in node['plan']['jobs'] if j.get('enabled', True)]
