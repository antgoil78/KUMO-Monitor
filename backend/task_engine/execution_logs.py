"""On-demand Snowflake logs, correlated with validated PostgreSQL executions."""
from collections import defaultdict

import config
import snowflake_client as sf
from kumo_repository import _load_execution_source

PROGRESS_COLUMNS = ('MODEL_NAME', 'TYPE', 'STATUS', 'PROGRESS', 'STARTED_DTTM', 'START_DTTM',
                    'FINISHED_DTTM', 'FINISH_DTTM', 'MODEL_NAME_PARENT')


def enrich(payload, setup=None, include_snowflake=True):
    contexts = payload.pop('snowflakeLogContexts', [])
    payload['workerEvents'] = payload['runLog']
    payload['runLog'] = []
    metadata = payload['snowflakeLogs'] = dict(status='NOT_STARTED', runIds=[], shared=False)
    if not contexts:
        return payload
    grouped = defaultdict(list)
    for context in contexts:
        grouped[context['runId']].append(context)
    metadata.update(runIds=list(grouped), shared=any(c['shared'] for c in contexts))
    if not include_snowflake:
        metadata['status'] = 'NOT_REQUESTED'
        return payload
    sources = [('runLog', lambda: config.RUN_LOG_TABLE, ('LOG_DTTM', 'ORIGIN', 'TYPE', 'MESSAGE'))]
    if any(c['type'] == 'DBT' for c in contexts):
        sources += [('modelProgress', lambda: config.MODEL_PROGRESS_TABLE, PROGRESS_COLUMNS),
                    ('testProgress', lambda: config.TEST_PROGRESS_TABLE, PROGRESS_COLUMNS)]
    try:
        if setup:
            setup()
        if not sf.is_configured():
            raise ConnectionError('Snowflake is not configured')
        # One service connection per explicit log read. No background reader is started.
        with sf.connection_scope(use_warehouse=True, include_context=True, force_service=True):
            for key, table, columns in sources:
                for run_id, jobs in grouped.items():
                    if key != 'runLog' and not any(j['type'] == 'DBT' for j in jobs):
                        continue
                    remaining = 5000 - len(payload[key])
                    if remaining <= 0:
                        payload['warnings'][key] = 'Showing the first 5000 records for this source.'
                        break
                    rows, warning = _load_execution_source(table(), run_id, columns, limit=remaining)
                    shared = any(j['shared'] for j in jobs)
                    payload[key].extend(dict(row, RUN_ID=run_id,
                        JOB_NAME='Shared workflow execution' if shared else jobs[0]['name']) for row in rows)
                    if warning:
                        payload['warnings'][key] = warning
        metadata['status'] = 'PARTIAL' if payload['warnings'] else 'LOADED'
    except Exception:
        metadata['status'] = 'UNAVAILABLE'
        for key, _, _ in sources:
            payload['warnings'][key] = 'Snowflake logs are unavailable. Refresh to try again; execution details and worker events remain available.'
    return payload
