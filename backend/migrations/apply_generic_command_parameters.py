"""Keep routing roles across parameter renames and resolve command parameters as data.

Read-only preflight by default. --apply adds one nullable column, backfills the
existing routing rows, and replaces only SP_GET_ENVIRONMENT and the shared
command resolver with COPY GRANTS. No jobs, tasks, schedules or runs are started.
Apply before releasing the app or renaming built-in parameter keys.
"""
import argparse
import hashlib
import json
import os
import re

from snowflake.connector import DictCursor
from apply_environment_routing import KEYS, identifier_path, load_environment, render_procedure
from apply_dbt_writeback_default import RESOLVER
from apply_workflow_command_templates import logical_body
from migration_support import connect

HELPER = dict(name='KUMO_DEV.MONITOR_META.SP_GET_ENVIRONMENT', signature='()',
              file='ddl/KUMO_DEV/MONITOR_META/procedures/SP_GET_ENVIRONMENT__2e38e77b22c3.sql')
# Reviewed definitions deployed before this change; normalization removes only
# the configured bootstrap address and helper namespace, not executable logic.
BEFORE = {
    'SP_GET_ENVIRONMENT': '4bda5aff900227aadba7b2b1586a4bf55d704378bf711cfef1bc476d9dc812ca',
    'SP_RESOLVE_WORKFLOW_COMMAND': 'b8f554d01dde23764b44620ccc42328c61ab1bf5f04af7ba72036f8220cf1818',
}


def normalized_body(ddl, environment):
    body = logical_body(ddl).strip()
    body = body.replace(environment['DATABASE'] + '.' + environment['META_SCHEMA'] + '.SP_GET_ENVIRONMENT',
                        '[ENVIRONMENT_HELPER]')
    return re.sub(r"var parameterTable = '[^']+';", "var parameterTable = '[ENVIRONMENT_TABLE]';", body)


def needs_update(live, desired, environment, name):
    actual = normalized_body(live, environment)
    if actual == normalized_body(desired, environment):
        return False
    if hashlib.sha256(actual.encode()).hexdigest() != BEFORE[name]:
        raise ValueError('Review live procedure drift before deployment: ' + name)
    return True


def plan_roles(rows):
    """Never reassign an existing role after its visible key has been renamed."""
    roles, keys, backfill = {}, set(), []
    for row in rows:
        key, role = row['PARAMETER_KEY'], row.get('PARAMETER_ROLE')
        if key in keys:
            raise ValueError('Duplicate environment parameter: ' + key)
        keys.add(key)
        if role:
            if role in roles:
                raise ValueError('Duplicate environment parameter role: ' + role)
            roles[role] = key
    for role in KEYS:
        if role not in roles:
            if role not in keys:
                raise ValueError('Missing routing parameter: ' + role)
            row = next(row for row in rows if row['PARAMETER_KEY'] == role)
            if row.get('PARAMETER_ROLE'):
                raise ValueError('Conflicting routing role: ' + role)
            roles[role] = role
            backfill.append(role)
    return backfill


def run(table, apply=False):
    table = identifier_path(table)
    with connect() as conn, conn.cursor(DictCursor) as cursor:
        cursor.execute("ALTER SESSION SET QUERY_TAG='KUMO_GENERIC_COMMAND_PARAMETERS'")
        environment, missing_raw = load_environment(cursor, table)
        if missing_raw:
            raise ValueError('Provision RAW_SCHEMA before applying this migration')
        cursor.execute(f"SELECT PARAMETER_KEY, GET(OBJECT_CONSTRUCT(*), 'PARAMETER_ROLE')::VARCHAR AS PARAMETER_ROLE "
                       f"FROM {table} WHERE INSTANCE_NAME='DEFAULT' AND PARAMETER_GROUP='ENVIRONMENT'")
        backfill = plan_roles(cursor.fetchall())
        cursor.execute(f'DESC TABLE {table}')
        column = next((row for row in cursor.fetchall() if row['name'] == 'PARAMETER_ROLE'), None)
        if column and not re.fullmatch(r'VARCHAR\(256\)', column['type'], re.I):
            raise ValueError('Unexpected PARAMETER_ROLE column type')
        changes = []
        for item in (HELPER, RESOLVER):
            signature, desired = render_procedure(item, environment, table)
            cursor.execute("SELECT GET_DDL('PROCEDURE', %s, TRUE) AS DDL", (signature,))
            if needs_update(cursor.fetchone()['DDL'], desired, environment, item['name'].split('.')[-1]):
                changes.append((signature, desired))
        report = dict(applied=apply, environment_table=table, add_role_column=not bool(column),
                      routing_roles_to_backfill=backfill, procedures_to_update=[sig for sig, _ in changes])
        if not apply:
            return report
        if not column:
            cursor.execute(f'ALTER TABLE {table} ADD COLUMN PARAMETER_ROLE VARCHAR(256)')
        # Snowflake DDL commits independently. Validate every procedure before
        # altering anything and keep this migration idempotent on partial retry.
        if backfill:
            cursor.execute('BEGIN TRANSACTION')
            try:
                for key in backfill:
                    cursor.execute(f"UPDATE {table} SET PARAMETER_ROLE=%s WHERE INSTANCE_NAME='DEFAULT' "
                                   "AND PARAMETER_GROUP='ENVIRONMENT' AND PARAMETER_KEY=%s AND PARAMETER_ROLE IS NULL", (key, key))
                    if cursor.rowcount != 1:
                        raise ValueError('Routing parameter changed during migration: ' + key)
                cursor.execute('COMMIT')
            except Exception:
                cursor.execute('ROLLBACK')
                raise
        for signature, desired in changes:
            cursor.execute(desired.replace('\nRETURNS ', '\nCOPY GRANTS\nRETURNS ', 1))
            cursor.execute("SELECT GET_DDL('PROCEDURE', %s, TRUE) AS DDL", (signature,))
            if needs_update(cursor.fetchone()['DDL'], desired, environment, signature.split('.')[-1].split('(')[0]):
                raise RuntimeError('Procedure readback differs after deployment: ' + signature)
        cursor.execute('CALL ' + environment['DATABASE'] + '.' + environment['META_SCHEMA'] + '.SP_GET_ENVIRONMENT()')
        result = next(iter(cursor.fetchone().values()))
        if isinstance(result, str):
            result = json.loads(result)
        if any(result.get(key) != value for key, value in environment.items()):
            raise RuntimeError('Routing verification failed after deployment')
        report.update(routing_verified=True, workflows_executed=False)
        return report


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--environment-table', default=os.getenv('KUMO_ENVIRONMENT_TABLE', 'KUMO_DEV.MONITOR_META.APPLICATION_PARAMETERS'))
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    print(json.dumps(run(args.environment_table, args.apply), indent=2))
