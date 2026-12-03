"""Allow named stage references in SQL command parameters; read-only by default.

--apply replaces only the selected environment's shared resolver with COPY
GRANTS. Verification resolves commands without executing them or starting jobs.
Older approved resolvers also receive the shared dbt full-refresh behavior.
"""
import argparse
import json
import os
import re

from apply_dbt_writeback_default import RESOLVER
from apply_environment_routing import identifier_path, load_environment, render_procedure
from apply_workflow_command_templates import logical_body
from migration_support import connect, replace_once
from snowflake.connector import DictCursor


STAGE_FUNCTION = r'function stageReference(value) { return /^@[A-Za-z_][A-Za-z0-9_$]*(?:\.[A-Za-z_][A-Za-z0-9_$]*){0,2}$/.test(value); }' + '\n'
FULL_REFRESH_BLOCK = """    if (definition.fullRefresh === true) {
      if (['build', 'run', 'seed'].indexOf(tokens[0]) < 0) fail('Full refresh is supported for dbt build, run and seed');
      if (args.indexOf('--full-refresh') < 0 && args.indexOf('-f') < 0) args.push('--full-refresh');
      result.fullRefresh = true;
    }
"""


def needs_update(live, desired):
    actual, expected = logical_body(live).strip(), logical_body(desired).strip()
    if actual == expected:
        return False
    previous = replace_once(expected, STAGE_FUNCTION, '')
    previous = replace_once(previous, '!identifier(value) && !stageReference(value) &&', '!identifier(value) &&')
    older = replace_once(previous, FULL_REFRESH_BLOCK, '')
    if actual not in (previous, older):
        raise ValueError('Review live command resolver drift before deployment')
    return True


def run(table, apply=False):
    table = identifier_path(table)
    with connect() as conn, conn.cursor(DictCursor) as cursor:
        cursor.execute("ALTER SESSION SET QUERY_TAG='KUMO_STAGE_COMMAND_PARAMETERS'")
        environment, missing_raw = load_environment(cursor, table)
        if missing_raw:
            raise ValueError('Provision RAW_SCHEMA before applying this targeted migration')
        signature, desired = render_procedure(RESOLVER, environment, table)
        cursor.execute("SELECT GET_DDL('PROCEDURE', %s, TRUE) AS DDL", (signature,))
        change = needs_update(cursor.fetchone()['DDL'], desired)
        cursor.execute(f"SELECT PARAMETER_VALUE FROM {table} WHERE INSTANCE_NAME='DEFAULT' "
                       "AND PARAMETER_GROUP='ENVIRONMENT' AND PARAMETER_KEY='LIM_STAGE' "
                       "AND ACTIVE_FL AND NOT IS_SECRET AND VALUE_TYPE='STRING'")
        stages = cursor.fetchall()
        stage = stages[0]['PARAMETER_VALUE'] if len(stages) == 1 else None
        if not isinstance(stage, str) or not re.fullmatch(r'@[A-Za-z_][A-Za-z0-9_$]*(?:\.[A-Za-z_][A-Za-z0-9_$]*){0,2}', stage):
            raise ValueError('Configure LIM_STAGE as an active, non-secret named stage reference')
        if not apply:
            return dict(applied=False, environment_table=table,
                        procedures_to_update=[signature] if change else [])
        if change:
            cursor.execute(desired.replace('\nRETURNS ', '\nCOPY GRANTS\nRETURNS ', 1))
            cursor.execute("SELECT GET_DDL('PROCEDURE', %s, TRUE) AS DDL", (signature,))
            if needs_update(cursor.fetchone()['DDL'], desired):
                raise RuntimeError('Command resolver readback differs after deployment')
        procedure = signature.split('(')[0]
        cases = [
            (dict(workflowType='SQL', sqlCommand='SELECT $1 FROM [LIM_STAGE]'),
             'SELECT $1 FROM ' + stage),
            (dict(workflowType='SQL', sqlCommand='SELECT 1'), 'SELECT 1'),
            (dict(workflowType='DBT', dbtCommand='build --select tag:daily'), None),
            (dict(workflowType='DBT', dbtCommand='build --select tag:daily', fullRefresh=True), None),
        ]
        for definition, expected in cases:
            cursor.execute(f'CALL {procedure}(PARSE_JSON(%s), NULL)', (json.dumps(definition),))
            result = next(iter(cursor.fetchone().values()))
            if isinstance(result, str):
                result = json.loads(result)
            matches = result.get('execSql') == expected if expected else result.get('execSql', '').endswith("' WRITEBACK = FALSE")
            if not result.get('ok') or not matches:
                raise RuntimeError('Command resolution verification failed for ' + definition['workflowType'])
            if definition.get('fullRefresh') and (not result.get('fullRefresh') or '--full-refresh' not in result.get('dbtCommand', '')):
                raise RuntimeError('Full-refresh command resolution verification failed')
        return dict(applied=True, environment_table=table,
                    updated_procedures=[signature] if change else [],
                    resolution_verified=True, workflows_executed=False)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--environment-table', default=os.getenv('KUMO_ENVIRONMENT_TABLE', 'KUMO_DEV.MONITOR_META.APPLICATION_PARAMETERS'))
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    print(json.dumps(run(args.environment_table, args.apply), indent=2))
