"""Prepare an existing app specification for the shared PostgreSQL engine.

Writes JSON only; does not connect, publish an image or update any service.
The PostgreSQL service and its persistent volume are never changed.
"""
import argparse
from copy import deepcopy
import json
from pathlib import Path
import re


def configure(specification, *, environment, image, digest, postgres_host, execution_enabled=False):
    if environment not in ('DEV', 'TST'):
        raise ValueError('Choose DEV or TST')
    if not re.fullmatch(r'[a-z0-9.-]+\.registry\.snowflakecomputing\.com/kumo_shared/monitor_app/monitor_repository/kumo-monitor:build-[a-z0-9-]+', image):
        raise ValueError('Choose a published shared app image')
    if not re.fullmatch(r'sha256:[a-f0-9]{64}', digest):
        raise ValueError('Supply the verified image digest')
    if not re.fullmatch(r'kumo-monitor-postgres-service\.[a-z0-9]+\.svc\.spcs\.internal', postgres_host):
        raise ValueError('Supply the environment PostgreSQL service DNS')
    if type(execution_enabled) is not bool:
        raise ValueError('execution_enabled must be boolean')
    result = deepcopy(specification)
    containers = result['spec']['containers']
    if len(containers) != 1:
        raise ValueError('Expected the maintained single-container app')
    app = containers[0]
    ns = f'KUMO_{environment}.MONITOR_APP'
    env = app.setdefault('env', {})
    if env.get('KUMO_ENV') != environment or env.get('KUMO_ENVIRONMENT_TABLE') != f'KUMO_{environment}.MONITOR_META.APPLICATION_PARAMETERS':
        raise ValueError('Existing app environment binding does not match the target')
    if app.get('volumeMounts') or result['spec'].get('volumes'):
        raise ValueError('Only the app service, without PostgreSQL volumes, can be updated')
    app.update(image=image, sha256='@'+digest)
    env.update(KUMO_TASK_PROTOTYPE_ENABLED='true', KUMO_POSTGRES_ENGINE_PRIMARY='true',
        KUMO_TASK_ENGINE_RUNTIME_ENABLED='true', KUMO_PG_BUSINESS_JOBS_ENABLED='true',
        KUMO_TASK_ENGINE_WORKER_ENABLED=str(execution_enabled).lower(),
        KUMO_ORCHESTRATION_RUNS_ENABLED=str(execution_enabled).lower(),
        KUMO_PG_NOTIFICATIONS_ENABLED='true', KUMO_POSTGRES_HOST=postgres_host,
        KUMO_POSTGRES_DATABASE='kumo_engine_'+environment.lower(),
        KUMO_PG_TASK_NAMESPACE=ns,KUMO_PG_TASK_ROLE='KUMO_ADMIN',KUMO_PG_TASK_WAREHOUSE='KUMO_ELT_GEN_1')
    for key in ('KUMO_POSTGRES_DSN','KUMO_POSTGRES_USER','KUMO_POSTGRES_PASSWORD'):
        env.pop(key,None)
    app['secrets'] = [s for s in app.get('secrets',[]) if s.get('envVarName') not in ('KUMO_POSTGRES_USER','KUMO_POSTGRES_PASSWORD')]
    for key, variable in [('username','KUMO_POSTGRES_USER'),('password','KUMO_POSTGRES_PASSWORD')]:
        app['secrets'].append(dict(snowflakeSecret=dict(objectName=ns+'.KUMO_MONITOR_POSTGRES_CREDENTIALS'),
                                   secretKeyRef=key,envVarName=variable))
    app['readinessProbe'] = dict(port=5000,path='/api/orchestration/task-engine/ready')
    # Match the verified DEV reservation within the existing shared one-node pool.
    app.setdefault('resources',{}).setdefault('requests',{})['cpu']='0.25'
    return result


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--specification',required=True,type=Path)
    parser.add_argument('--env',required=True,choices=['DEV','TST'])
    parser.add_argument('--image',required=True)
    parser.add_argument('--digest',required=True)
    parser.add_argument('--postgres-host',required=True)
    parser.add_argument('--execution-enabled',action='store_true')
    parser.add_argument('--output',required=True,type=Path)
    args=parser.parse_args()
    args.output.write_text(json.dumps(configure(json.loads(args.specification.read_text()),environment=args.env,
        image=args.image,digest=args.digest,postgres_host=args.postgres_host,execution_enabled=args.execution_enabled),indent=2)+'\n')
