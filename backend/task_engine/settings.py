from dataclasses import dataclass
import os
import re


@dataclass(frozen=True)
class Settings:
    dsn: str
    namespace: str = 'KUMO_DEV.MONITOR_APP'
    warehouse: str = 'KUMO_ELT_GEN_1'
    role: str = 'KUMO_ADMIN'
    poll_seconds: int = 5
    lease_seconds: int = 120
    max_recovery_checks: int = 6

    def __post_init__(self):
        if self.namespace not in ('KUMO_DEV.MONITOR_APP', 'KUMO_TST.MONITOR_APP'):
            raise ValueError('The task engine is limited to the DEV or TST app namespace')
        for value in (self.warehouse, self.role):
            if not re.fullmatch(r'[A-Z_][A-Z0-9_$]*', value):
                raise ValueError('Use a single unquoted warehouse/role identifier')
        if not self.dsn or not 1 <= self.poll_seconds <= 60 or self.lease_seconds < 90:
            raise ValueError('Configure PostgreSQL, a 1–60 second poll interval and a lease of at least 90 seconds')

    @classmethod
    def from_environment(cls):
        if os.getenv('KUMO_TASK_PROTOTYPE_ENABLED', '').lower() != 'true':
            raise PermissionError('The PostgreSQL task prototype is disabled')
        environment = os.getenv('KUMO_ENV', 'DEV').strip().upper()
        if environment not in ('DEV', 'TST'):
            raise PermissionError('The task engine supports DEV and TST only')
        namespace = f'KUMO_{environment}.MONITOR_APP'
        parameter_table = f'KUMO_{environment}.MONITOR_META.APPLICATION_PARAMETERS'
        if os.getenv('KUMO_ENVIRONMENT_TABLE', parameter_table).upper() != parameter_table:
            raise ValueError('Environment parameter table must match the task engine environment')
        if os.getenv('KUMO_PG_TASK_NAMESPACE', namespace).upper() != namespace:
            raise ValueError('Task namespace must match KUMO_ENV')
        dsn=os.getenv('KUMO_POSTGRES_DSN', '')
        if not dsn and os.getenv('KUMO_POSTGRES_HOST'):
            from psycopg.conninfo import make_conninfo
            dsn=make_conninfo(host=os.environ['KUMO_POSTGRES_HOST'],port=os.getenv('KUMO_POSTGRES_PORT','5432'),
                dbname=os.getenv('KUMO_POSTGRES_DATABASE','kumo_engine_'+environment.lower()),user=os.getenv('KUMO_POSTGRES_USER',''),
                password=os.getenv('KUMO_POSTGRES_PASSWORD',''),sslmode=os.getenv('KUMO_POSTGRES_SSLMODE','prefer'))
        if dsn:
            from psycopg.conninfo import conninfo_to_dict
            database = conninfo_to_dict(dsn).get('dbname', '')
            if (environment == 'TST' and database != 'kumo_engine_tst') or (environment == 'DEV' and database == 'kumo_engine_tst'):
                raise ValueError('PostgreSQL database must match KUMO_ENV')
        return cls(dsn, namespace=namespace,
                   warehouse=os.getenv('KUMO_PG_TASK_WAREHOUSE', 'KUMO_ELT_GEN_1').upper(),
                   role=os.getenv('KUMO_PG_TASK_ROLE', 'KUMO_ADMIN').upper(),
                   poll_seconds=int(os.getenv('KUMO_PG_TASK_POLL_SECONDS', '5')))

    @property
    def environment(self):
        return self.namespace.split('.')[0].removeprefix('KUMO_')

    @property
    def metadata_namespace(self):
        return self.namespace.rsplit('.', 1)[0] + '.MONITOR_META'
