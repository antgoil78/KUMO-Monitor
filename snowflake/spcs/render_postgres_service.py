"""Prepare a DEV/TST PostgreSQL service; never connect or replace storage."""
import argparse
from pathlib import Path
import re
from string import Template

from render_service import identifier, SHARED_COMPUTE_POOL


def render(image, compute_pool=SHARED_COMPUTE_POOL, owner_role='KUMO_ADMIN', *, environment='DEV', digest=None):
    environment=environment.strip().upper()
    if environment not in ('DEV','TST'):
        raise ValueError('Choose DEV or TST')
    if not re.fullmatch(r'/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/kumo-monitor-postgres:[A-Za-z0-9_.-]+', image):
        raise ValueError('Use the versioned kumo-monitor-postgres image in the Snowflake repository')
    pool=identifier(compute_pool);owner=identifier(owner_role)
    namespace=f'KUMO_{environment}.MONITOR_APP'
    spec=Template(Path(__file__).with_name('postgres.yaml.template').read_text()).substitute(
        POSTGRES_IMAGE=image,POSTGRES_DATABASE='kumo_engine_'+environment.lower(),
        POSTGRES_SECRET=namespace+'.KUMO_MONITOR_POSTGRES_CREDENTIALS')
    if digest is not None:
        if not re.fullmatch(r'sha256:[a-f0-9]{64}',digest):
            raise ValueError('Use a sha256 image digest')
        spec=spec.replace('      image: '+image+'\n','      image: '+image+'\n      sha256: "@'+digest+'"\n')
    return (f'USE ROLE {owner};\n'
            '-- The credential is provisioned separately; no password belongs in this file.\n'
            '-- CREATE deliberately fails if the database service already exists. Never replace its volume.\n'
            f'CREATE SERVICE {namespace}.KUMO_MONITOR_POSTGRES_SERVICE\n'
            f'  IN COMPUTE POOL {pool}\n  FROM SPECIFICATION $$\n{spec}$$\n'
            '  MIN_INSTANCES=1 MAX_INSTANCES=1;\n'
            f'GRANT SERVICE ROLE {namespace}.KUMO_MONITOR_POSTGRES_SERVICE!ALL_ENDPOINTS_USAGE '
            f'TO ROLE {owner};\n')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env',choices=['DEV','TST'],default='DEV')
    parser.add_argument('--image',required=True)
    parser.add_argument('--digest')
    parser.add_argument('--compute-pool',default=SHARED_COMPUTE_POOL)
    parser.add_argument('--owner-role',default='KUMO_ADMIN')
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    args.output.write_text(render(args.image,args.compute_pool,args.owner_role,environment=args.env,digest=args.digest))
