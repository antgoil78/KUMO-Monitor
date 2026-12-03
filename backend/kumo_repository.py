import json
import re
import shlex
import time
import uuid
from datetime import datetime, timezone

from snowflake.connector import DictCursor

import config
import snowflake_client as sf
from workflow_commands import DBT_PROJECT_TEMPLATE, DBT_TARGET_TEMPLATE, validate_definition
from utils import normalize_rows, row_get, sql_escape, parse_variant_array, next_run, format_task_name

_describe_cache = {}
_object_exists_cache = {}
_last_run_lock_cleanup_monotonic = 0.0
_engine_state_cache = None
_engine_state_cache_monotonic = 0.0
_dependency_choices_cache = None
_dependency_choices_cache_monotonic = 0.0


def _query(sql, params=None):
    """Run KUMO metadata/admin queries through the SPCS service context.

    Caller-rights is used to identify the browser user, but the KUMO admin
    tables and workflow queue/history are application-owned objects. Using the
    service context avoids every caller needing direct object privileges on
    KUMO_ADMIN.WORKFLOW_MANAGER.
    """
    return sf.query_service(sql, params=params or {}, use_warehouse=True, include_context=True)


def _execute(sql, params=None):
    """Execute KUMO metadata/admin DML through the SPCS service context."""
    return sf.execute_service(sql, params=params or {}, use_warehouse=True, include_context=True)


def load_dependency_editor(workflow_id=None):
    """Load workflow/model choices and dependency rules for the editor."""
    global _dependency_choices_cache, _dependency_choices_cache_monotonic
    choices_fresh = _dependency_choices_cache and time.monotonic() - _dependency_choices_cache_monotonic < 300
    with sf.connection(use_warehouse=True, include_context=True, force_service=True) as conn:
        cur = conn.cursor(DictCursor)
        try:
            if choices_fresh:
                workflows, models = _dependency_choices_cache
            else:
                workflows = normalize_rows(_fetch_with_cursor(cur, f"""
                    SELECT WORKFLOW_ID, WORKFLOW_NAME, WORKFLOW_GROUP
                      FROM {config.T_WORKFLOWS}
                     ORDER BY WORKFLOW_GROUP, WORKFLOW_NAME, WORKFLOW_ID
                """))
                models = normalize_rows(_fetch_with_cursor(cur, f"""
                    SELECT DISTINCT MODEL_NAME
                      FROM {config.MODEL_STATUS_TABLE}
                     WHERE MODEL_NAME IS NOT NULL
                     ORDER BY MODEL_NAME
                """))
                _dependency_choices_cache = (workflows, models)
                _dependency_choices_cache_monotonic = time.monotonic()
            workflow_filter = "WHERE WORKFLOW_ID = %(workflow_id)s" if workflow_id else ""
            rules = normalize_rows(_fetch_with_cursor(cur, f"""
                SELECT WORKFLOW_ID, DEPENDEE_TYPE, DEPENDEE_ID,
                       SUCCESS, WARNING, ERROR, NEWER, ACTIVE_FL
                  FROM {config.WORKFLOW_DEP_RULE_TABLE}
                  {workflow_filter}
                 ORDER BY WORKFLOW_ID, DEPENDEE_TYPE DESC, DEPENDEE_ID ASC
            """, {"workflow_id": workflow_id} if workflow_id else {}))
        finally:
            cur.close()
    return {
        "workflows": [{
            "workflowId": row.get("WORKFLOW_ID"),
            "workflowName": row.get("WORKFLOW_NAME") or row.get("WORKFLOW_ID"),
            "workflowGroup": row.get("WORKFLOW_GROUP") or "",
        } for row in workflows],
        "models": [row.get("MODEL_NAME") for row in models if row.get("MODEL_NAME")],
        "rules": [{
            "workflowId": row.get("WORKFLOW_ID"),
            "dependeeType": str(row.get("DEPENDEE_TYPE") or "WORKFLOW").upper(),
            "dependeeId": row.get("DEPENDEE_ID"),
            "success": bool(row.get("SUCCESS")),
            "warning": bool(row.get("WARNING")),
            "error": bool(row.get("ERROR")),
            "newer": bool(row.get("NEWER")),
            "activeFl": bool(row.get("ACTIVE_FL")),
        } for row in rules],
    }


def save_dependency_rule(payload, create=False):
    workflow_id = str(payload.get("workflowId") or "").strip()
    dependee_type = str(payload.get("dependeeType") or "").strip().upper()
    dependee_id = str(payload.get("dependeeId") or "").strip()
    original_dependee_id = str(payload.get("originalDependeeId") or dependee_id).strip()
    if not workflow_id or not dependee_id:
        raise ValueError("workflowId and dependeeId are required")
    if dependee_type not in ("WORKFLOW", "MODEL"):
        raise ValueError("dependeeType must be WORKFLOW or MODEL")

    params = {
        "workflow_id": workflow_id,
        "dependee_type": dependee_type.lower(),
        "dependee_id": dependee_id,
        "original_dependee_id": original_dependee_id,
        "success": bool(payload.get("success")),
        "warning": bool(payload.get("warning")),
        "error": bool(payload.get("error")),
        "newer": bool(payload.get("newer")),
        "active_fl": bool(payload.get("activeFl")),
    }
    if create:
        _execute(
            f"""
            INSERT INTO {config.WORKFLOW_DEP_RULE_TABLE}
              (WORKFLOW_ID, DEPENDEE_TYPE, DEPENDEE_ID, SUCCESS, WARNING, ERROR, NEWER, ACTIVE_FL)
            VALUES
              (%(workflow_id)s, %(dependee_type)s, %(dependee_id)s,
               %(success)s, %(warning)s, %(error)s, %(newer)s, %(active_fl)s)
            """,
            params,
        )
    else:
        _execute(
            f"""
            UPDATE {config.WORKFLOW_DEP_RULE_TABLE}
               SET DEPENDEE_TYPE = %(dependee_type)s,
                   DEPENDEE_ID = %(dependee_id)s,
                   SUCCESS = %(success)s,
                   WARNING = %(warning)s,
                   ERROR = %(error)s,
                   NEWER = %(newer)s,
                   ACTIVE_FL = %(active_fl)s
             WHERE WORKFLOW_ID = %(workflow_id)s
               AND DEPENDEE_ID = %(original_dependee_id)s
            """,
            params,
        )
    return {**params, "original_dependee_id": dependee_id}


def delete_dependency_rule(workflow_id, dependee_id):
    workflow_id = str(workflow_id or "").strip()
    dependee_id = str(dependee_id or "").strip()
    if not workflow_id or not dependee_id:
        raise ValueError("workflowId and dependeeId are required")
    _execute(
        f"""
        DELETE FROM {config.WORKFLOW_DEP_RULE_TABLE}
         WHERE WORKFLOW_ID = %(workflow_id)s
           AND DEPENDEE_ID = %(dependee_id)s
        """,
        {"workflow_id": workflow_id, "dependee_id": dependee_id},
    )


def verify_dependency_rules(workflow_id):
    workflow_id = str(workflow_id or "").strip()
    if not workflow_id:
        raise ValueError("workflowId is required")
    procedure = str(config.RULE_VERIFY_PROCEDURE or "").strip()
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_$]*\.[A-Za-z_][A-Za-z0-9_$]*\.[A-Za-z_][A-Za-z0-9_$]*", procedure):
        raise RuntimeError("KUMO_RULE_VERIFY_PROCEDURE must be a three-part Snowflake procedure name")
    database, schema, _ = procedure.split(".")
    database_argument = ", %(database)s"
    with sf.connection(use_warehouse=True, include_context=True, force_service=True) as conn:
        cur = conn.cursor(DictCursor)
        try:
            cur.execute(f"USE DATABASE {database}")
            cur.execute(f"USE SCHEMA {schema}")
            rows = normalize_rows(_fetch_with_cursor(
                cur,
                f"CALL {procedure}(NULL, %(workflow_id)s{database_argument})",
                {"workflow_id": workflow_id, "database": database},
            ))
        finally:
            cur.close()
    return [{
        "resultRuleset": bool(row.get("RESULT_RULESET")),
        "dependeeType": row.get("DEPENDEE_TYPE"),
        "dependeeName": row.get("DEPENDEE_NAME"),
        "acceptedStatus": row.get("ACCEPTED_STATUS"),
        "dependencyStatus": row.get("DEP_STATUS"),
        "resultStatus": bool(row.get("RESULT_STATUS")),
        "mustBeNewer": bool(row.get("MUST_BE_NEWER")),
        "loadedDttm": row.get("LOADED_DTTM"),
        "dependencyLoadedDttm": row.get("DEP_LOADED_DTTM"),
        "resultMustBeNewer": bool(row.get("RESULT_MUST_BE_NEWER")),
        "runId": row.get("RUN_ID"),
    } for row in rows]


PARAMETER_GROUPS = {"ENVIRONMENT", "SYSTEM"}
PARAMETER_VALUE_TYPES = {"STRING", "INTEGER", "BOOLEAN", "JSON"}


def load_application_parameters(instance_name="DEFAULT"):
    rows = normalize_rows(_query(
        f"""
        SELECT INSTANCE_NAME, PARAMETER_GROUP, PARAMETER_KEY, PARAMETER_VALUE,
               VALUE_TYPE, DESCRIPTION, IS_SECRET, ACTIVE_FL,
               CREATED_DTTM, CREATED_BY, UPDATED_DTTM, UPDATED_BY,
               GET(OBJECT_CONSTRUCT(*), 'PARAMETER_ROLE')::VARCHAR AS PARAMETER_ROLE
          FROM {config.T_APPLICATION_PARAMETERS}
         WHERE INSTANCE_NAME = %(instance_name)s
         ORDER BY PARAMETER_GROUP, PARAMETER_KEY
        """,
        {"instance_name": str(instance_name or "DEFAULT").strip().upper()},
    ))
    return [{
        "instanceName": row.get("INSTANCE_NAME"),
        "parameterGroup": row.get("PARAMETER_GROUP"),
        "parameterKey": row.get("PARAMETER_KEY"),
        "parameterRole": row.get("PARAMETER_ROLE"),
        "parameterValue": row.get("PARAMETER_VALUE"),
        "valueType": row.get("VALUE_TYPE"),
        "description": row.get("DESCRIPTION") or "",
        "isSecret": bool(row.get("IS_SECRET")),
        "activeFl": bool(row.get("ACTIVE_FL")),
        "createdDttm": row.get("CREATED_DTTM"),
        "createdBy": row.get("CREATED_BY"),
        "updatedDttm": row.get("UPDATED_DTTM"),
        "updatedBy": row.get("UPDATED_BY"),
    } for row in rows]


def _validated_parameter(payload):
    instance_name = str(payload.get("instanceName") or "DEFAULT").strip().upper()
    parameter_group = str(payload.get("parameterGroup") or "").strip().upper()
    parameter_key = str(payload.get("parameterKey") or "").strip().upper()
    value_type = str(payload.get("valueType") or "STRING").strip().upper()
    value = "" if payload.get("parameterValue") is None else str(payload.get("parameterValue"))
    if parameter_group not in PARAMETER_GROUPS:
        raise ValueError("parameterGroup must be ENVIRONMENT or SYSTEM")
    if value_type not in PARAMETER_VALUE_TYPES:
        raise ValueError("valueType must be STRING, INTEGER, BOOLEAN or JSON")
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*", parameter_key):
        raise ValueError("Parameter keys must start with a letter and contain only letters, numbers and underscores")
    if value_type == "INTEGER":
        int(value)
    elif value_type == "BOOLEAN" and value.strip().lower() not in ("true", "false"):
        raise ValueError("Boolean parameter values must be true or false")
    elif value_type == "JSON":
        json.loads(value)
    return {
        "instance_name": instance_name,
        "parameter_group": parameter_group,
        "parameter_key": parameter_key,
        "parameter_value": value,
        "value_type": value_type,
        "description": str(payload.get("description") or "").strip(),
        "is_secret": bool(payload.get("isSecret")),
        "active_fl": bool(payload.get("activeFl")),
        "original_group": str(payload.get("originalGroup") or parameter_group).strip().upper(),
        "original_key": str(payload.get("originalKey") or parameter_key).strip().upper(),
    }


def save_application_parameter(payload, create=False):
    params = _validated_parameter(payload)
    if create:
        _execute(f"""
            INSERT INTO {config.T_APPLICATION_PARAMETERS}
              (INSTANCE_NAME, PARAMETER_GROUP, PARAMETER_KEY, PARAMETER_VALUE,
               VALUE_TYPE, DESCRIPTION, IS_SECRET, ACTIVE_FL)
            VALUES
              (%(instance_name)s, %(parameter_group)s, %(parameter_key)s, %(parameter_value)s,
               %(value_type)s, %(description)s, %(is_secret)s, %(active_fl)s)
        """, params)
    else:
        _execute(f"""
            UPDATE {config.T_APPLICATION_PARAMETERS}
               SET PARAMETER_GROUP = %(parameter_group)s,
                   PARAMETER_KEY = %(parameter_key)s,
                   PARAMETER_VALUE = %(parameter_value)s,
                   VALUE_TYPE = %(value_type)s,
                   DESCRIPTION = %(description)s,
                   IS_SECRET = %(is_secret)s,
                   ACTIVE_FL = %(active_fl)s,
                   UPDATED_DTTM = SYSDATE(),
                   UPDATED_BY = CURRENT_USER()
             WHERE INSTANCE_NAME = %(instance_name)s
               AND PARAMETER_GROUP = %(original_group)s
               AND PARAMETER_KEY = %(original_key)s
        """, params)
    return params


def delete_application_parameter(instance_name, parameter_group, parameter_key):
    _execute(f"""
        DELETE FROM {config.T_APPLICATION_PARAMETERS}
         WHERE INSTANCE_NAME = %(instance_name)s
           AND PARAMETER_GROUP = %(parameter_group)s
           AND PARAMETER_KEY = %(parameter_key)s
    """, {
        "instance_name": str(instance_name or "DEFAULT").strip().upper(),
        "parameter_group": str(parameter_group or "").strip().upper(),
        "parameter_key": str(parameter_key or "").strip().upper(),
    })


def _fetch_with_cursor(cur, sql, params=None):
    cur.execute(sql, params or {})
    try:
        return cur.fetchall()
    except Exception:
        return []


def _describe_table_with_cursor(cur, fqn):
    if fqn in _describe_cache:
        return _describe_cache[fqn]
    rows = _fetch_with_cursor(cur, f"DESC TABLE {fqn}")
    out = {}
    for row in rows:
        name = row_get(row, "name", "NAME")
        typ = row_get(row, "type", "TYPE")
        if name:
            out[str(name).upper()] = str(typ)
    _describe_cache[fqn] = out
    return out


def clear_cache():
    _describe_cache.clear()


def describe_table(fqn):
    if fqn in _describe_cache:
        return _describe_cache[fqn]
    rows = _query(f"DESC TABLE {fqn}")
    out = {}
    for row in rows:
        name = row_get(row, "name", "NAME")
        typ = row_get(row, "type", "TYPE")
        if name:
            out[str(name).upper()] = str(typ)
    _describe_cache[fqn] = out
    return out


def object_exists(full_name):
    key = str(full_name or "").upper()
    if key in _object_exists_cache:
        return _object_exists_cache[key]
    try:
        _query(f"SELECT 1 FROM {full_name} LIMIT 1")
        _object_exists_cache[key] = True
        return True
    except Exception:
        _object_exists_cache[key] = False
        return False


ACTIVE_RUN_STATUSES = {
    "INITIATING", "QUEUED", "PENDING", "REQUESTED", "SCHEDULED",
    "RUNNING", "IN_PROGRESS", "EXECUTING", "STARTING"
}
TERMINAL_RUN_STATUSES = {
    "SUCCESS", "SUCCEEDED", "COMPLETED", "OK",
    "FAILED", "FAILURE", "ERROR", "CANCELLED", "CANCELED", "SKIPPED"
}
RUN_STATUS_RANK = {
    "INITIATING": 10,
    "REQUESTED": 20,
    "PENDING": 20,
    "SCHEDULED": 20,
    "QUEUED": 20,
    "STARTING": 30,
    "RUNNING": 30,
    "IN_PROGRESS": 30,
    "EXECUTING": 30,
    "SUCCESS": 40,
    "SUCCEEDED": 40,
    "COMPLETED": 40,
    "OK": 40,
    "FAILED": 40,
    "FAILURE": 40,
    "ERROR": 40,
    "CANCELLED": 40,
    "CANCELED": 40,
    "SKIPPED": 40,
}


def _status_rank_sql(expr):
    cases = " ".join([f"WHEN '{status}' THEN {rank}" for status, rank in sorted(RUN_STATUS_RANK.items())])
    return f"(CASE UPPER(COALESCE({expr}, '')) {cases} ELSE 0 END)"


class WorkflowAlreadyActive(RuntimeError):
    def __init__(self, lock):
        self.lock = lock or {}
        workflow_name = self.lock.get("workflowName") or self.lock.get("workflowId") or "Workflow"
        status = self.lock.get("status") or "ACTIVE"
        requested_by = self.lock.get("requestedBy") or self.lock.get("requestedByUser") or ""
        suffix = f" Requested by {requested_by}." if requested_by else ""
        super().__init__(f"{workflow_name} is already {status}.{suffix}")


def _run_lock_table_available():
    return bool(getattr(config, "T_APP_WORKFLOW_RUN_LOCKS", None)) and object_exists(config.T_APP_WORKFLOW_RUN_LOCKS)


def _lock_payload(row):
    r = {str(k).upper(): v for k, v in dict(row).items()}
    return {
        "lockId": r.get("LOCK_ID"),
        "workflowId": r.get("WORKFLOW_ID"),
        "workflowName": r.get("WORKFLOW_NAME"),
        "runId": r.get("RUN_ID"),
        "status": r.get("STATUS") or "QUEUED",
        "requestedBy": r.get("REQUESTED_BY") or r.get("REQUESTED_BY_USER") or "UNKNOWN",
        "requestedByUser": r.get("REQUESTED_BY_USER") or "",
        "requestedByRole": r.get("REQUESTED_BY_ROLE") or "",
        "requestedAt": r.get("REQUESTED_AT"),
        "lastSeenAt": r.get("LAST_SEEN_AT"),
        "updatedAt": r.get("UPDATED_AT") or r.get("LAST_SEEN_AT") or r.get("REQUESTED_AT"),
        "lockExpiresAt": r.get("LOCK_EXPIRES_AT"),
        "message": r.get("MESSAGE") or "",
    }


def cleanup_workflow_run_locks():
    """Release UI locks once history reaches a terminal state, and expire stale locks."""
    global _last_run_lock_cleanup_monotonic
    now = time.monotonic()
    if now - _last_run_lock_cleanup_monotonic < 30:
        return
    _last_run_lock_cleanup_monotonic = now

    terminal = ", ".join([f"'{s}'" for s in sorted(TERMINAL_RUN_STATUSES)])
    active = ", ".join([f"'{s}'" for s in sorted(ACTIVE_RUN_STATUSES)])

    # A syntax error or task timeout can prevent a temporary execution task from
    # reaching SP_SQL_COMPLETE/SP_DBT_COMPLETE. Reconcile those failures from
    # Snowflake's authoritative task history. Do not infer failure from elapsed
    # time or a missing ENGINE_QUERY_ID; successful legacy runs omit that id too.
    try:
        failed_tasks = normalize_rows(_query(
            f"""
            SELECT
              tmp.RUN_ID,
              tmp.WORKFLOW_ID,
              th.QUERY_ID,
              CONVERT_TIMEZONE('UTC', th.COMPLETED_TIME)::TIMESTAMP_NTZ AS END_TIME,
              th.ERROR_MESSAGE
            FROM TABLE({config.DB}.INFORMATION_SCHEMA.TASK_HISTORY(
              SCHEDULED_TIME_RANGE_START => DATEADD('day', -7, CURRENT_TIMESTAMP()),
              SCHEDULED_TIME_RANGE_END => CURRENT_TIMESTAMP(),
              DATABASE_NAME => '{sql_escape(config.DB)}',
              SCHEMA_NAME => '{sql_escape(config.SCHEMA)}',
              ERROR_ONLY => TRUE,
              RESULT_LIMIT => 10000
            )) th
            JOIN {config.T_WORKFLOW_TMP_TASKS} tmp
              ON UPPER(th.NAME) = UPPER(tmp.TASK_NAME)
            JOIN {config.T_HISTORY} h
              ON h.RUN_ID = tmp.RUN_ID
            WHERE th.STATE = 'FAILED'
              AND UPPER(COALESCE(h.STATUS, '')) IN ({active})
            QUALIFY ROW_NUMBER() OVER (
              PARTITION BY tmp.RUN_ID ORDER BY th.SCHEDULED_TIME DESC
            ) = 1
            """
        ))
        utc_now = "CONVERT_TIMEZONE('UTC', CURRENT_TIMESTAMP())::TIMESTAMP_NTZ"
        for failed in failed_tasks:
            error_message = str(failed.get("ERROR_MESSAGE") or "Snowflake execution task failed")
            _execute(
                f"""
                UPDATE {config.T_HISTORY}
                SET STATUS = 'FAILED',
                    END_TIME = COALESCE(END_TIME, %(end_time)s::TIMESTAMP_NTZ, {utc_now}),
                    ERROR_MESSAGE = %(error_message)s,
                    UPDATED_AT = {utc_now}
                WHERE RUN_ID = %(run_id)s
                  AND UPPER(COALESCE(STATUS, '')) IN ({active})
                """,
                {"run_id": failed.get("RUN_ID"), "error_message": error_message,
                 "end_time": failed.get("END_TIME")},
            )
            _execute(
                f"""UPDATE {config.T_QUEUE} SET STATUS = 'FAILED'
                    WHERE RUN_ID = %(run_id)s
                      AND UPPER(COALESCE(STATUS, '')) IN ({active})""",
                {"run_id": failed.get("RUN_ID")},
            )
            # A timeout also bypasses the DBT completion status update. Match
            # RUN_ID so recovering an older run cannot overwrite a newer one.
            status_table = getattr(config, "WORKFLOW_STATUS_TABLE", None)
            if status_table and object_exists(status_table):
                _execute(
                    f"""
                    UPDATE {status_table}
                    SET STATUS = 'ERROR',
                        LOADED_DTTM = COALESCE(%(end_time)s::TIMESTAMP_NTZ, {utc_now})
                    WHERE WORKFLOW_ID = %(workflow_id)s
                      AND RUN_ID = %(run_id)s
                      AND UPPER(COALESCE(STATUS, '')) = 'PROCESSING'
                    """,
                    {"workflow_id": failed.get("WORKFLOW_ID"),
                     "run_id": failed.get("RUN_ID"), "end_time": failed.get("END_TIME")},
                )
    except Exception:
        # Lock cleanup is best effort and must never take down monitor reads.
        pass

    if not _run_lock_table_available():
        return

    try:
        _execute(
            f"""
            UPDATE {config.T_APP_WORKFLOW_RUN_LOCKS} l
            SET
              STATUS = UPPER(h.STATUS),
              RELEASED_AT = COALESCE(h.END_TIME, CURRENT_TIMESTAMP()),
              RELEASE_REASON = 'HISTORY_TERMINAL',
              MESSAGE = 'Released from workflow history terminal status',
              UPDATED_AT = CURRENT_TIMESTAMP()
            FROM {config.T_HISTORY} h
            WHERE l.RELEASED_AT IS NULL
              AND l.RUN_ID IS NOT NULL
              AND h.RUN_ID = l.RUN_ID
              AND UPPER(COALESCE(h.STATUS, '')) IN ({terminal})
            """
        )
    except Exception:
        pass

    try:
        _execute(
            f"""
            UPDATE {config.T_APP_WORKFLOW_RUN_LOCKS}
            SET
              STATUS = 'EXPIRED',
              RELEASED_AT = CURRENT_TIMESTAMP(),
              RELEASE_REASON = 'TTL_EXPIRED',
              MESSAGE = 'Released by TTL expiry',
              UPDATED_AT = CURRENT_TIMESTAMP()
            WHERE RELEASED_AT IS NULL
              AND LOCK_EXPIRES_AT < CURRENT_TIMESTAMP()
            """
        )
    except Exception:
        pass


def load_active_run_locks(limit=500):
    cleanup_workflow_run_locks()
    if not _run_lock_table_available():
        return []
    limit = max(1, min(int(limit or 500), 2000))
    rows = _query(
        f"""
        SELECT
          LOCK_ID,
          WORKFLOW_ID,
          WORKFLOW_NAME,
          RUN_ID,
          STATUS,
          REQUESTED_BY,
          REQUESTED_BY_USER,
          REQUESTED_BY_ROLE,
          REQUESTED_AT,
          LAST_SEEN_AT,
          UPDATED_AT,
          LOCK_EXPIRES_AT,
          MESSAGE
        FROM {config.T_APP_WORKFLOW_RUN_LOCKS}
        WHERE RELEASED_AT IS NULL
          AND LOCK_EXPIRES_AT >= CURRENT_TIMESTAMP()
        QUALIFY ROW_NUMBER() OVER (
          PARTITION BY WORKFLOW_ID
          ORDER BY REQUESTED_AT ASC NULLS LAST, UPDATED_AT ASC NULLS LAST
        ) = 1
        ORDER BY REQUESTED_AT DESC NULLS LAST
        LIMIT {limit}
        """
    )
    return [_lock_payload(row) for row in rows]


def upsert_workflow_run_lock(lock, actor=None, client_ip="", user_agent=""):
    """Best-effort shared UI lock upsert for cross-instance/container visibility.

    This is intentionally a single MERGE with no readback. The request path uses
    in-process state for immediacy; this durable copy is for other instances and
    browsers routed elsewhere by ingress.
    """
    if not lock or not lock.get("workflowId") or not _run_lock_table_available():
        return

    actor = actor or {}
    status = str(lock.get("status") or "INITIATING").upper()
    run_id = lock.get("runId") or ""
    params = {
        "lock_id": lock.get("lockId") or str(uuid.uuid4()),
        "workflow_id": lock.get("workflowId"),
        "workflow_name": lock.get("workflowName") or lock.get("workflowId"),
        "run_id": run_id,
        "status": status,
        "requested_by": lock.get("requestedBy") or actor.get("displayName") or actor.get("userName") or "UNKNOWN",
        "requested_by_user": lock.get("requestedByUser") or actor.get("userName") or "UNKNOWN",
        "requested_by_role": lock.get("requestedByRole") or actor.get("roleName") or "Unknown role",
        "session_mode": actor.get("mode") or sf.connection_mode(),
        "client_ip": client_ip or "",
        "user_agent": (user_agent or "")[:1000],
        "ttl_minutes": int(getattr(config, "KUMO_RUN_LOCK_TTL_MINUTES", 360)),
        "message": lock.get("message") or "",
        "extra_json": json.dumps({"actor": actor, "lock": lock}, default=str),
    }
    _execute(
        f"""
        MERGE INTO {config.T_APP_WORKFLOW_RUN_LOCKS} t
        USING (
          SELECT
            %(lock_id)s AS LOCK_ID,
            %(workflow_id)s AS WORKFLOW_ID,
            %(workflow_name)s AS WORKFLOW_NAME,
            NULLIF(%(run_id)s, '') AS RUN_ID,
            %(status)s AS STATUS,
            %(requested_by)s AS REQUESTED_BY,
            %(requested_by_user)s AS REQUESTED_BY_USER,
            %(requested_by_role)s AS REQUESTED_BY_ROLE,
            %(session_mode)s AS SESSION_MODE,
            %(client_ip)s AS CLIENT_IP,
            %(user_agent)s AS USER_AGENT,
            %(message)s AS MESSAGE,
            PARSE_JSON(%(extra_json)s) AS EXTRA
        ) s
        ON t.WORKFLOW_ID = s.WORKFLOW_ID
           AND t.RELEASED_AT IS NULL
           AND t.LOCK_EXPIRES_AT >= CURRENT_TIMESTAMP()
        WHEN MATCHED THEN UPDATE SET
          LOCK_ID = COALESCE(t.LOCK_ID, s.LOCK_ID),
          WORKFLOW_NAME = s.WORKFLOW_NAME,
          RUN_ID = COALESCE(s.RUN_ID, t.RUN_ID),
          STATUS = IFF({_status_rank_sql('s.STATUS')} >= {_status_rank_sql('t.STATUS')}, s.STATUS, t.STATUS),
          REQUESTED_BY = s.REQUESTED_BY,
          REQUESTED_BY_USER = s.REQUESTED_BY_USER,
          REQUESTED_BY_ROLE = s.REQUESTED_BY_ROLE,
          SESSION_MODE = s.SESSION_MODE,
          LAST_SEEN_AT = CURRENT_TIMESTAMP(),
          LOCK_EXPIRES_AT = DATEADD('minute', %(ttl_minutes)s, CURRENT_TIMESTAMP()),
          CLIENT_IP = s.CLIENT_IP,
          USER_AGENT = s.USER_AGENT,
          MESSAGE = s.MESSAGE,
          EXTRA = s.EXTRA,
          UPDATED_AT = CURRENT_TIMESTAMP()
        WHEN NOT MATCHED THEN INSERT (
          LOCK_ID,
          WORKFLOW_ID,
          WORKFLOW_NAME,
          RUN_ID,
          STATUS,
          REQUESTED_BY,
          REQUESTED_BY_USER,
          REQUESTED_BY_ROLE,
          SESSION_MODE,
          REQUESTED_AT,
          LAST_SEEN_AT,
          LOCK_EXPIRES_AT,
          CLIENT_IP,
          USER_AGENT,
          MESSAGE,
          EXTRA,
          UPDATED_AT
        ) VALUES (
          s.LOCK_ID,
          s.WORKFLOW_ID,
          s.WORKFLOW_NAME,
          s.RUN_ID,
          s.STATUS,
          s.REQUESTED_BY,
          s.REQUESTED_BY_USER,
          s.REQUESTED_BY_ROLE,
          s.SESSION_MODE,
          CURRENT_TIMESTAMP(),
          CURRENT_TIMESTAMP(),
          DATEADD('minute', %(ttl_minutes)s, CURRENT_TIMESTAMP()),
          s.CLIENT_IP,
          s.USER_AGENT,
          s.MESSAGE,
          s.EXTRA,
          CURRENT_TIMESTAMP()
        )
        """,
        params,
    )


def release_workflow_run_lock_for_run(workflow_id, run_id=None, status="RELEASED", reason="RELEASED", error_message=None):
    if not workflow_id or not _run_lock_table_available():
        return
    params = {
        "workflow_id": workflow_id,
        "run_id": run_id or "",
        "status": status,
        "reason": reason,
        "error_message": error_message or "",
    }
    run_filter = "AND (%(run_id)s = '' OR RUN_ID = %(run_id)s)"
    _execute(
        f"""
        UPDATE {config.T_APP_WORKFLOW_RUN_LOCKS}
        SET
          STATUS = %(status)s,
          RELEASED_AT = CURRENT_TIMESTAMP(),
          RELEASE_REASON = %(reason)s,
          ERROR_MESSAGE = %(error_message)s,
          UPDATED_AT = CURRENT_TIMESTAMP()
        WHERE RELEASED_AT IS NULL
          AND WORKFLOW_ID = %(workflow_id)s
          {run_filter}
        """,
        params,
    )


def active_run_lock_for_workflow(workflow_id):
    workflow_id = str(workflow_id or "").strip()
    if not workflow_id or not _run_lock_table_available():
        return None
    cleanup_workflow_run_locks()
    rows = _query(
        f"""
        SELECT
          LOCK_ID,
          WORKFLOW_ID,
          WORKFLOW_NAME,
          RUN_ID,
          STATUS,
          REQUESTED_BY,
          REQUESTED_BY_USER,
          REQUESTED_BY_ROLE,
          REQUESTED_AT,
          LAST_SEEN_AT,
          UPDATED_AT,
          LOCK_EXPIRES_AT,
          MESSAGE
        FROM {config.T_APP_WORKFLOW_RUN_LOCKS}
        WHERE WORKFLOW_ID = %(workflow_id)s
          AND RELEASED_AT IS NULL
          AND LOCK_EXPIRES_AT >= CURRENT_TIMESTAMP()
        ORDER BY REQUESTED_AT ASC NULLS LAST, UPDATED_AT ASC NULLS LAST
        LIMIT 1
        """,
        {"workflow_id": workflow_id},
    )
    return _lock_payload(rows[0]) if rows else None


def active_history_run_for_workflow(workflow_id):
    """Fallback guard based on persisted workflow history if the UI lock table is missing/stale."""
    active = ", ".join([f"'{s}'" for s in sorted(ACTIVE_RUN_STATUSES)])
    h_types = describe_table(config.T_HISTORY)
    order_expr = "COALESCE(REQUESTED_AT, START_TIME, END_TIME)" if "REQUESTED_AT" in h_types else "COALESCE(START_TIME, END_TIME)"
    requested_at_expr = "REQUESTED_AT" if "REQUESTED_AT" in h_types else "NULL"
    requested_by_expr = "REQUESTED_BY" if "REQUESTED_BY" in h_types else "NULL"
    try:
        rows = _query(
            f"""
            SELECT
              WORKFLOW_ID,
              RUN_ID,
              STATUS,
              {requested_at_expr} AS REQUESTED_AT,
              {requested_by_expr} AS REQUESTED_BY
            FROM {config.T_HISTORY}
            WHERE WORKFLOW_ID = %(workflow_id)s
              AND UPPER(COALESCE(STATUS, '')) IN ({active})
            ORDER BY {order_expr} DESC NULLS LAST, RUN_ID DESC
            LIMIT 1
            """,
            {"workflow_id": workflow_id},
        )
        if not rows:
            return None
        r = {str(k).upper(): v for k, v in dict(rows[0]).items()}
        return {
            "lockId": None,
            "workflowId": r.get("WORKFLOW_ID"),
            "workflowName": None,
            "runId": r.get("RUN_ID"),
            "status": r.get("STATUS") or "QUEUED",
            "requestedBy": r.get("REQUESTED_BY") or "UNKNOWN",
            "requestedAt": r.get("REQUESTED_AT"),
            "message": "Active run found in workflow history",
        }
    except Exception:
        return None


def acquire_workflow_run_lock(workflow_id, workflow_name=None, actor=None, client_ip=None, user_agent=None):
    """Create an immediate application-level run lock before queue/history catches up."""
    workflow_id = str(workflow_id or "").strip()
    if not workflow_id:
        raise ValueError("workflow_id is required")

    existing = active_run_lock_for_workflow(workflow_id) or active_history_run_for_workflow(workflow_id)
    if existing:
        if workflow_name and not existing.get("workflowName"):
            existing["workflowName"] = workflow_name
        raise WorkflowAlreadyActive(existing)

    if not _run_lock_table_available():
        return {
            "lockId": str(uuid.uuid4()),
            "workflowId": workflow_id,
            "workflowName": workflow_name,
            "status": "INITIATING",
            "requestedBy": (actor or {}).get("displayName") or (actor or {}).get("userName") or "UNKNOWN",
            "requestedAt": datetime.now(timezone.utc).isoformat(),
            "message": "In-memory lock only because APP_WORKFLOW_RUN_LOCKS is missing",
        }

    lock_id = str(uuid.uuid4())
    actor = actor or {}
    params = {
        "lock_id": lock_id,
        "workflow_id": workflow_id,
        "workflow_name": workflow_name or workflow_id,
        "status": "INITIATING",
        "requested_by": actor.get("displayName") or actor.get("userName") or "UNKNOWN",
        "requested_by_user": actor.get("userName") or "UNKNOWN",
        "requested_by_role": actor.get("roleName") or "Unknown role",
        "session_mode": actor.get("mode") or sf.connection_mode(),
        "client_ip": client_ip or "",
        "user_agent": (user_agent or "")[:1000],
        "ttl_minutes": int(getattr(config, "KUMO_RUN_LOCK_TTL_MINUTES", 360)),
        "extra_json": json.dumps({"actor": actor}, default=str),
    }
    _execute(
        f"""
        INSERT INTO {config.T_APP_WORKFLOW_RUN_LOCKS} (
          LOCK_ID,
          WORKFLOW_ID,
          WORKFLOW_NAME,
          STATUS,
          REQUESTED_BY,
          REQUESTED_BY_USER,
          REQUESTED_BY_ROLE,
          SESSION_MODE,
          REQUESTED_AT,
          LAST_SEEN_AT,
          LOCK_EXPIRES_AT,
          CLIENT_IP,
          USER_AGENT,
          MESSAGE,
          EXTRA,
          UPDATED_AT
        )
        SELECT
          %(lock_id)s,
          %(workflow_id)s,
          %(workflow_name)s,
          %(status)s,
          %(requested_by)s,
          %(requested_by_user)s,
          %(requested_by_role)s,
          %(session_mode)s,
          CURRENT_TIMESTAMP(),
          CURRENT_TIMESTAMP(),
          DATEADD('minute', %(ttl_minutes)s, CURRENT_TIMESTAMP()),
          %(client_ip)s,
          %(user_agent)s,
          'Manual run request accepted by UI',
          PARSE_JSON(%(extra_json)s),
          CURRENT_TIMESTAMP()
        WHERE NOT EXISTS (
          SELECT 1
          FROM {config.T_APP_WORKFLOW_RUN_LOCKS}
          WHERE WORKFLOW_ID = %(workflow_id)s
            AND RELEASED_AT IS NULL
            AND LOCK_EXPIRES_AT >= CURRENT_TIMESTAMP()
        )
        """,
        params,
    )

    lock = active_run_lock_for_workflow(workflow_id)
    if not lock or str(lock.get("lockId")) != lock_id:
        raise WorkflowAlreadyActive(lock or active_history_run_for_workflow(workflow_id))
    return lock


def mark_workflow_run_lock_queued(workflow_id, lock_id, run_id):
    if not lock_id or not _run_lock_table_available():
        return active_run_lock_for_workflow(workflow_id)
    _execute(
        f"""
        UPDATE {config.T_APP_WORKFLOW_RUN_LOCKS}
        SET
          RUN_ID = %(run_id)s,
          STATUS = 'QUEUED',
          LAST_SEEN_AT = CURRENT_TIMESTAMP(),
          MESSAGE = 'Queued. Waiting for dispatcher pickup.',
          UPDATED_AT = CURRENT_TIMESTAMP()
        WHERE LOCK_ID = %(lock_id)s
          AND WORKFLOW_ID = %(workflow_id)s
          AND RELEASED_AT IS NULL
        """,
        {"workflow_id": workflow_id, "lock_id": lock_id, "run_id": run_id},
    )
    return active_run_lock_for_workflow(workflow_id)


def release_workflow_run_lock(lock_id=None, workflow_id=None, status="RELEASED", reason="RELEASED", error_message=None):
    if not _run_lock_table_available():
        return
    where = []
    params = {"status": status, "reason": reason, "error_message": error_message or ""}
    if lock_id:
        where.append("LOCK_ID = %(lock_id)s")
        params["lock_id"] = lock_id
    if workflow_id:
        where.append("WORKFLOW_ID = %(workflow_id)s")
        params["workflow_id"] = workflow_id
    if not where:
        return
    _execute(
        f"""
        UPDATE {config.T_APP_WORKFLOW_RUN_LOCKS}
        SET
          STATUS = %(status)s,
          RELEASED_AT = CURRENT_TIMESTAMP(),
          RELEASE_REASON = %(reason)s,
          ERROR_MESSAGE = %(error_message)s,
          UPDATED_AT = CURRENT_TIMESTAMP()
        WHERE RELEASED_AT IS NULL
          AND {' AND '.join(where)}
        """,
        params,
    )


def apply_active_run_locks(workflows):
    locks = {str(lock.get("workflowId")): lock for lock in load_active_run_locks()}
    if not locks:
        return workflows
    out = []
    for workflow in workflows:
        item = dict(workflow)
        lock = locks.get(str(item.get("workflowId")))
        if lock:
            actual_status = str(item.get("lastStatus") or "").upper()
            lock_status = str(lock.get("status") or "QUEUED").upper()
            same_run = lock.get("runId") and str(item.get("lastRunId") or "") == str(lock.get("runId"))
            if not (same_run and actual_status in ("RUNNING", "IN_PROGRESS", "EXECUTING", "STARTING")):
                item["lastStatus"] = lock_status
                if lock.get("runId"):
                    item["lastRunId"] = lock.get("runId")
                item["lastRequestedAt"] = lock.get("requestedAt") or item.get("lastRequestedAt")
                item["lastRequestedBy"] = lock.get("requestedBy") or item.get("lastRequestedBy")
            item["runLocked"] = True
            item["runLock"] = lock
        out.append(item)
    return out


def load_history(limit=200):
    limit = max(1, min(int(limit or 200), 2000))
    h_types = describe_table(config.T_HISTORY)
    history_cols = [f"h.{col}" for col in h_types if col != "WORKFLOW_NAME"]
    workflow_name_expr = (
        "COALESCE(h.WORKFLOW_NAME, w.WORKFLOW_NAME, h.WORKFLOW_ID) AS WORKFLOW_NAME"
        if "WORKFLOW_NAME" in h_types
        else "COALESCE(w.WORKFLOW_NAME, h.WORKFLOW_ID) AS WORKFLOW_NAME"
    )
    order_expr = "COALESCE(h.REQUESTED_AT, h.START_TIME, h.END_TIME)" if "REQUESTED_AT" in h_types else "COALESCE(h.START_TIME, h.END_TIME)"
    rows = _query(
        f"""
        SELECT
          {', '.join(history_cols)},
          {workflow_name_expr}
        FROM {config.T_HISTORY} h
        LEFT JOIN {config.T_WORKFLOWS} w ON w.WORKFLOW_ID = h.WORKFLOW_ID
        ORDER BY {order_expr} DESC NULLS LAST
        LIMIT {limit}
        """
    )
    return normalize_rows(rows)


def load_workflow_history(workflow_id, limit=100):
    limit = max(1, min(int(limit or 100), 1000))
    h_types = describe_table(config.T_HISTORY)
    order_expr = "COALESCE(REQUESTED_AT, START_TIME, END_TIME)" if "REQUESTED_AT" in h_types else "COALESCE(START_TIME, END_TIME)"
    rows = _query(
        f"""
        SELECT *
        FROM {config.T_HISTORY}
        WHERE WORKFLOW_ID = %(workflow_id)s
        ORDER BY {order_expr} DESC NULLS LAST
        LIMIT {limit}
        """,
        {"workflow_id": workflow_id},
    )
    return normalize_rows(rows)


def _load_execution_source(table_name, run_id, wanted_columns, limit=5000):
    """Load a run-scoped operational table while tolerating optional sources."""
    if not table_name:
        return [], "Source is not configured"
    try:
        columns = describe_table(table_name)
        if "RUN_ID" not in columns:
            return [], f"{table_name} does not contain RUN_ID"
        selected_columns = [column for column in wanted_columns if column in columns]
        if not selected_columns:
            return [], f"{table_name} does not contain any supported log columns"
        order_columns = [col for col in ("LOG_DTTM", "PROGRESS_DTTM", "STARTED_DTTM", "FINISHED_DTTM", "STATUS_DTTM", "SRT", "CREATED_AT", "UPDATED_AT") if col in columns]
        order_sql = f" ORDER BY {', '.join(order_columns)}" if order_columns else ""
        rows = _query(
            f"SELECT {', '.join(selected_columns)} FROM {table_name} WHERE RUN_ID = %(run_id)s{order_sql} LIMIT {int(limit)}",
            {"run_id": run_id},
        )
        return normalize_rows(rows), None
    except Exception as exc:
        return [], str(exc)


def load_execution_log(run_id, workflow_id=None):
    if not run_id:
        raise ValueError("run_id is required")

    history_types = describe_table(config.T_HISTORY)
    history_columns = [column for column in (
        "RUN_ID", "WORKFLOW_ID", "STATUS", "REQUESTED_BY", "REQUESTED_AT",
        "START_TIME", "END_TIME", "TRIGGER_SOURCE", "ERROR_MESSAGE", "PAYLOAD_MESSAGE",
    ) if column in history_types]
    workflow_name_expr = (
        "COALESCE(h.WORKFLOW_NAME, w.WORKFLOW_NAME, h.WORKFLOW_ID) AS WORKFLOW_NAME"
        if "WORKFLOW_NAME" in history_types
        else "COALESCE(w.WORKFLOW_NAME, h.WORKFLOW_ID) AS WORKFLOW_NAME"
    )
    workflow_filter = " AND h.WORKFLOW_ID = %(workflow_id)s" if workflow_id else ""
    history_rows = normalize_rows(_query(
        f"""
        SELECT {', '.join(f'h.{column}' for column in history_columns)}, {workflow_name_expr},
               COALESCE(w.WORKFLOW_TYPE, 'DBT') AS WORKFLOW_TYPE
        FROM {config.T_HISTORY} h
        LEFT JOIN {config.T_WORKFLOWS} w ON w.WORKFLOW_ID = h.WORKFLOW_ID
        WHERE h.RUN_ID = %(run_id)s{workflow_filter}
        LIMIT 1
        """,
        {"run_id": run_id, "workflow_id": workflow_id},
    ))

    history = history_rows[0] if history_rows else None
    is_dbt = str((history or {}).get("WORKFLOW_TYPE") or "DBT").strip().upper() == "DBT"
    sources = {"modelProgress": [], "testProgress": [], "runLog": []}
    warnings = {}
    if is_dbt:
        progress_columns = (
            "MODEL_NAME", "TYPE", "STATUS", "PROGRESS", "STARTED_DTTM", "START_DTTM",
            "FINISHED_DTTM", "FINISH_DTTM", "MODEL_NAME_PARENT",
        )
        for key, table_name, wanted_columns in (
            ("modelProgress", config.MODEL_PROGRESS_TABLE, progress_columns),
            ("testProgress", config.TEST_PROGRESS_TABLE, progress_columns),
            ("runLog", config.RUN_LOG_TABLE, ("LOG_DTTM", "ORIGIN", "TYPE", "MESSAGE")),
        ):
            source_rows, warning = _load_execution_source(table_name, run_id, wanted_columns)
            sources[key] = source_rows
            if warning:
                warnings[key] = warning

    return {
        "runId": run_id,
        "history": history,
        **sources,
        "warnings": warnings,
    }


def get_workflow_run_status(workflow_id, run_id):
    if not workflow_id or not run_id:
        return None
    h_types = describe_table(config.T_HISTORY)
    select_cols = ["WORKFLOW_ID", "RUN_ID", "STATUS"]
    for col in ("START_TIME", "END_TIME", "REQUESTED_AT", "REQUESTED_BY", "TRIGGER_SOURCE"):
        if col in h_types:
            select_cols.append(col)
    rows = normalize_rows(_query(
        f"""
        SELECT {', '.join(select_cols)}
        FROM {config.T_HISTORY}
        WHERE WORKFLOW_ID = %(workflow_id)s
          AND RUN_ID = %(run_id)s
        LIMIT 1
        """,
        {"workflow_id": workflow_id, "run_id": run_id},
    ))
    if not rows:
        return None
    row = {str(k).upper(): v for k, v in rows[0].items()}
    return {
        "workflowId": row.get("WORKFLOW_ID"),
        "runId": row.get("RUN_ID"),
        "status": row.get("STATUS"),
        "lastStartTime": row.get("START_TIME"),
        "lastEndTime": row.get("END_TIME"),
        "lastRequestedAt": row.get("REQUESTED_AT"),
        "lastRequestedBy": row.get("REQUESTED_BY"),
        "lastTriggerSource": row.get("TRIGGER_SOURCE"),
    }


def load_tasks():
    try:
        return normalize_rows(_query(f"SELECT * FROM {config.T_TASKS}"))
    except Exception:
        return []


def upstream_workflows_for(workflow_id):
    workflow_id = str(workflow_id or "").strip()
    if not workflow_id:
        return []
    rows = normalize_rows(_query(
        f"""
        SELECT
          WORKFLOW_ID,
          ON_SUCCESS,
          ON_FAIL
        FROM {config.T_TASKS}
        """
    ))
    upstream = []
    for row in rows:
        parent_id = str(row.get("WORKFLOW_ID") or "")
        if not parent_id or parent_id == workflow_id:
            continue
        if workflow_id in set(parse_variant_array(row.get("ON_SUCCESS")) + parse_variant_array(row.get("ON_FAIL"))):
            upstream.append(parent_id)
    return upstream


def get_engine_state(refresh=False, raise_on_error=False):
    global _engine_state_cache, _engine_state_cache_monotonic

    if config.LEGACY_ENGINE_RETIRED:
        return dict(task='X_TASK_WF_MASTER_DISPATCHER', taskFqn=config.APP_NAMESPACE + '.X_TASK_WF_MASTER_DISPATCHER',
                    state='SUSPENDED', status='RETIRED', retired=True)

    now = time.monotonic()
    if not refresh and _engine_state_cache and now - _engine_state_cache_monotonic < 30:
        return dict(_engine_state_cache)

    def rdict(row):
        return {str(k).upper(): v for k, v in dict(row).items()}

    task_name = "TASK_WF_MASTER_DISPATCHER"
    result = {"task": task_name, "taskFqn": f"{config.APP_NAMESPACE}.{task_name}", "state": None, "status": "MISSING"}
    try:
        # Keep status and controls scoped to the same configured engine schema.
        # A database-wide fallback could report another schema's dispatcher.
        rows = _query(f"SHOW TASKS LIKE '{task_name}' IN SCHEMA {config.APP_NAMESPACE}")
        for row in rows or []:
            d = rdict(row)
            if str(d.get("NAME", "")).upper() == task_name:
                state = str(d.get("STATE", "")).upper().strip()
                result.update(state=state, status=_engine_status(state))
                break
    except Exception as exc:
        _engine_state_cache = None
        if raise_on_error:
            raise
        return {**result, "status": "UNKNOWN", "error": str(exc)}
    _engine_state_cache = dict(result)
    _engine_state_cache_monotonic = now
    return result


def set_engine_enabled(enabled):
    """Explicitly resume/suspend only this application's master dispatcher."""
    global _engine_state_cache, _engine_state_cache_monotonic
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be a boolean")
    action = "RESUME" if enabled else "SUSPEND"
    # Even a failed/timed-out request may have reached Snowflake.
    _engine_state_cache = None
    _engine_state_cache_monotonic = 0.0
    _execute(f"ALTER TASK {config.APP_NAMESPACE}.TASK_WF_MASTER_DISPATCHER {action}")
    try:
        return get_engine_state(refresh=True, raise_on_error=True)
    except Exception as exc:
        raise RuntimeError(
            f"The engine {action.lower()} command succeeded, but its current state could not be read. "
            f"Refresh the engine status before trying again: {exc}"
        ) from exc


def _engine_status(state):
    if state in ("STARTED", "RESUMED"):
        return "RUNNING"
    if state == "SUSPENDED":
        return "STOPPED"
    return state or "UNKNOWN"


def load_monitor_rows():
    wf_types = describe_table(config.T_WORKFLOWS)
    t_types = describe_table(config.T_TASKS)
    h_types = describe_table(config.T_HISTORY)

    has_desc = "DESCRIPTION" in wf_types
    has_workflow_type = "WORKFLOW_TYPE" in wf_types
    has_sql_command = "SQL_COMMAND" in wf_types
    has_schedule_cron = "SCHEDULE_CRON" in t_types
    has_schedule = "SCHEDULE" in t_types
    has_tz = "SCHEDULE_TIMEZONE" in t_types
    has_task_enabled = "IS_ENABLED" in t_types
    has_requested_at = "REQUESTED_AT" in h_types
    has_requested_by = "REQUESTED_BY" in h_types
    has_trigger_source = "TRIGGER_SOURCE" in h_types
    has_error_message = "ERROR_MESSAGE" in h_types
    has_payload_message = "PAYLOAD_MESSAGE" in h_types

    desc_expr = "w.DESCRIPTION" if has_desc else "NULL"
    workflow_type_expr = "w.WORKFLOW_TYPE" if has_workflow_type else "'DBT'"
    sql_command_expr = "w.SQL_COMMAND" if has_sql_command else "NULL"
    order_expr = "COALESCE(hh.END_TIME, hh.START_TIME, hh.REQUESTED_AT)" if has_requested_at else "COALESCE(hh.END_TIME, hh.START_TIME)"
    active_statuses = ", ".join([f"'{s}'" for s in sorted(ACTIVE_RUN_STATUSES)])

    extra_select = []
    if has_requested_at:
        extra_select.append("hh.REQUESTED_AT")
    if has_requested_by:
        extra_select.append("hh.REQUESTED_BY")
    if has_trigger_source:
        extra_select.append("hh.TRIGGER_SOURCE")
    if has_error_message:
        extra_select.append("hh.ERROR_MESSAGE")
    if has_payload_message:
        extra_select.append("hh.PAYLOAD_MESSAGE")
    extra_sql = (", " + ", ".join(extra_select)) if extra_select else ""

    q = f"""
    WITH LAST_RUN AS (
      SELECT
        hh.WORKFLOW_ID,
        hh.RUN_ID,
        hh.STATUS,
        hh.START_TIME,
        hh.END_TIME
        {extra_sql}
      FROM {config.T_HISTORY} hh
      QUALIFY ROW_NUMBER() OVER (
        PARTITION BY hh.WORKFLOW_ID
        ORDER BY
          IFF(UPPER(COALESCE(hh.STATUS, '')) IN ({active_statuses}), 0, 1),
          {order_expr} DESC NULLS LAST,
          hh.RUN_ID DESC
      ) = 1
    ),
    ONE_TASK AS (
      SELECT
        t.WORKFLOW_ID,
        {('t.SCHEDULE_CRON' if has_schedule_cron else ('t.SCHEDULE' if has_schedule else 'NULL'))} AS SCHEDULE_ANY,
        {('t.SCHEDULE_TIMEZONE' if has_tz else "'UTC'")} AS SCHEDULE_TIMEZONE,
        {('t.IS_ENABLED' if has_task_enabled else 'TRUE')} AS IS_ENABLED,
        {('t.ON_SUCCESS' if 'ON_SUCCESS' in t_types else 'NULL')} AS ON_SUCCESS,
        {('t.ON_FAIL' if 'ON_FAIL' in t_types else 'NULL')} AS ON_FAIL
      FROM {config.T_TASKS} t
      QUALIFY ROW_NUMBER() OVER (PARTITION BY t.WORKFLOW_ID ORDER BY t.WORKFLOW_ID) = 1
    )
    SELECT
      w.WORKFLOW_ID,
      w.WORKFLOW_GROUP,
      w.WORKFLOW_NAME,
      {workflow_type_expr} AS WORKFLOW_TYPE,
      {desc_expr} AS DESCRIPTION,
      w.DBT_COMMAND,
      w.DBT_PROJECT_FQN,
      w.DBT_TARGET,
      w.DBT_WORKSPACE,
      {sql_command_expr} AS SQL_COMMAND,
      w.IS_ENABLED AS WORKFLOW_ENABLED,
      tt.SCHEDULE_ANY AS SCHEDULE_CRON,
      tt.SCHEDULE_TIMEZONE AS SCHEDULE_TIMEZONE,
      tt.IS_ENABLED AS TASK_ENABLED,
      tt.ON_SUCCESS AS ON_SUCCESS,
      tt.ON_FAIL AS ON_FAIL,
      lr.RUN_ID AS LAST_RUN_ID,
      lr.STATUS AS LAST_STATUS,
      lr.START_TIME AS LAST_START_TIME,
      lr.END_TIME AS LAST_END_TIME
      {(', lr.REQUESTED_AT AS LAST_REQUESTED_AT' if has_requested_at else '')}
      {(', lr.REQUESTED_BY AS LAST_REQUESTED_BY' if has_requested_by else '')}
      {(', lr.TRIGGER_SOURCE AS LAST_TRIGGER_SOURCE' if has_trigger_source else '')},
      {('lr.ERROR_MESSAGE AS LAST_ERROR_MESSAGE,' if has_error_message else '')}
      {('lr.PAYLOAD_MESSAGE AS LAST_PAYLOAD_MESSAGE,' if has_payload_message else '')}
      CASE
        WHEN lr.START_TIME IS NULL OR lr.END_TIME IS NULL THEN NULL
        ELSE DATEDIFF('second', lr.START_TIME, lr.END_TIME)
      END AS LAST_DURATION_SECONDS
    FROM {config.T_WORKFLOWS} w
    LEFT JOIN ONE_TASK tt ON tt.WORKFLOW_ID = w.WORKFLOW_ID
    LEFT JOIN LAST_RUN lr ON lr.WORKFLOW_ID = w.WORKFLOW_ID
    ORDER BY w.WORKFLOW_GROUP, w.WORKFLOW_NAME
    """
    rows = normalize_rows(_query(q))
    return apply_active_run_locks(_order_and_enrich(rows))


def _order_and_enrich(rows):
    children_of = {}
    row_by_id = {}
    for row in rows:
        workflow_id = str(row.get("WORKFLOW_ID") or "")
        if not workflow_id:
            continue
        row_by_id[workflow_id] = row
        for col in ("ON_SUCCESS", "ON_FAIL"):
            for child_id in parse_variant_array(row.get(col)):
                if child_id and child_id != "[]":
                    children_of.setdefault(workflow_id, []).append((child_id, col))

    child_ids = {cid for kids in children_of.values() for cid, _ in kids}
    ordered = []
    seen = set()

    def add_row(workflow_id, indent=0, parent_id=None, dependency_trigger=None):
        if workflow_id in seen or workflow_id not in row_by_id:
            return
        seen.add(workflow_id)
        row = dict(row_by_id[workflow_id])
        row["INDENT"] = indent
        row["PARENT_WORKFLOW_ID"] = parent_id
        row["PARENT_WORKFLOW_NAME"] = (
            row_by_id.get(parent_id, {}).get("WORKFLOW_NAME") if parent_id else None
        )
        row["DEPENDENCY_TRIGGER"] = dependency_trigger
        ordered.append(row)
        for child_id, trigger in children_of.get(workflow_id, []):
            add_row(child_id, indent + 1, workflow_id, trigger)

    for row in rows:
        wid = str(row.get("WORKFLOW_ID") or "")
        if wid and wid not in child_ids:
            add_row(wid, 0)
    for row in rows:
        wid = str(row.get("WORKFLOW_ID") or "")
        if wid and wid not in seen:
            add_row(wid, 0)

    run_ids = [str(r.get("LAST_RUN_ID")) for r in ordered if str(r.get("LAST_STATUS", "")).upper() in ("RUNNING", "IN_PROGRESS", "EXECUTING") and r.get("LAST_RUN_ID")]
    progress = load_progress_for_runs(run_ids) if run_ids else {}

    enriched = []
    for row in ordered:
        status = str(row.get("LAST_STATUS") or "-").upper()
        progress_obj = progress.get(str(row.get("LAST_RUN_ID")))
        if progress_obj is None and status in ("RUNNING", "IN_PROGRESS", "EXECUTING"):
            progress_obj = {"total": None, "done": None, "running": None, "failed": None, "percent": None}

        enriched.append({
            "workflowId": row.get("WORKFLOW_ID"),
            "workflowGroup": row.get("WORKFLOW_GROUP") or "Ungrouped",
            "workflowName": row.get("WORKFLOW_NAME") or "",
            "workflowType": row.get("WORKFLOW_TYPE") or "DBT",
            "dbtCommand": row.get("DBT_COMMAND") or "",
            "description": row.get("DESCRIPTION") or "",
            "workflowEnabled": bool(row.get("WORKFLOW_ENABLED", True)),
            "taskEnabled": bool(row.get("TASK_ENABLED", True)),
            "lastRunId": row.get("LAST_RUN_ID"),
            "lastStatus": row.get("LAST_STATUS") or "-",
            "lastStartTime": row.get("LAST_START_TIME"),
            "lastEndTime": row.get("LAST_END_TIME"),
            "lastDurationSeconds": row.get("LAST_DURATION_SECONDS"),
            "lastRequestedAt": row.get("LAST_REQUESTED_AT"),
            "lastRequestedBy": row.get("LAST_REQUESTED_BY"),
            "lastTriggerSource": row.get("LAST_TRIGGER_SOURCE"),
            "lastErrorMessage": row.get("LAST_ERROR_MESSAGE"),
            "lastPayloadMessage": row.get("LAST_PAYLOAD_MESSAGE"),
            "scheduleCron": row.get("SCHEDULE_CRON") or "-",
            "scheduleTimezone": row.get("SCHEDULE_TIMEZONE") or "UTC",
            "nextRunTime": next_run(row.get("SCHEDULE_CRON"), row.get("SCHEDULE_TIMEZONE") or "UTC") if bool(row.get("TASK_ENABLED", True)) else None,
            "indent": int(row.get("INDENT") or 0),
            "parentWorkflowId": row.get("PARENT_WORKFLOW_ID"),
            "parentWorkflowName": row.get("PARENT_WORKFLOW_NAME"),
            "dependencyTrigger": row.get("DEPENDENCY_TRIGGER"),
            "progress": progress_obj,
        })
    return enriched


def load_progress_for_runs(run_ids):
    if not run_ids or not config.MODEL_PROGRESS_TABLE:
        return {}
    quoted = ", ".join([f"'{sql_escape(x)}'" for x in run_ids])
    q = f"""
    SELECT
      RUN_ID,
      COUNT(*) AS TOTAL,
      SUM(IFF(UPPER(PROGRESS) = 'FINISHED', 1, 0)) AS DONE,
      SUM(IFF(UPPER(PROGRESS) = 'STARTED', 1, 0)) AS RUNNING,
      SUM(IFF(UPPER(PROGRESS) = 'QUEUED', 1, 0)) AS QUEUED,
      SUM(IFF(UPPER(PROGRESS) = 'SKIPPED', 1, 0)) AS SKIPPED,
      SUM(IFF(UPPER(STATUS) = 'ERROR', 1, 0)) AS FAILED,
      SUM(IFF(UPPER(STATUS) = 'WARNING', 1, 0)) AS WARNING
    FROM {config.MODEL_PROGRESS_TABLE}
    WHERE RUN_ID IN ({quoted})
    GROUP BY RUN_ID
    """
    out = {}
    try:
        rows = normalize_rows(_query(q))
        for row in rows:
            total = int(row.get("TOTAL") or 0)
            done = int(row.get("DONE") or 0)
            failed = int(row.get("FAILED") or 0)
            running = int(row.get("RUNNING") or 0)
            queued = int(row.get("QUEUED") or 0)
            skipped = int(row.get("SKIPPED") or 0)
            warning = int(row.get("WARNING") or 0)
            percent = round(((done + skipped) / total) * 100) if total else None
            out[str(row.get("RUN_ID"))] = {
                "total": total, "done": done, "running": running,
                "queued": queued, "skipped": skipped, "failed": failed,
                "warning": warning, "percent": percent,
            }
    except Exception:
        return {}
    return out


def build_summary(workflows):
    statuses = [str(w.get("lastStatus") or "-").upper() for w in workflows]
    total = len(statuses)
    success = sum(s in ("SUCCESS", "SUCCEEDED", "COMPLETED", "OK") for s in statuses)
    failed = sum(s in ("FAILED", "FAILURE", "ERROR") for s in statuses)
    running = sum(s in ("RUNNING", "IN_PROGRESS", "EXECUTING", "INITIATING") for s in statuses)
    queued = sum(s in ("QUEUED", "PENDING", "REQUESTED", "SCHEDULED") for s in statuses)
    return {"total": total, "success": success, "failed": failed, "running": running, "queued": queued}


def _extract_run_id_from_call_result(rows):
    """Best-effort extraction of a RUN_ID from a stored procedure result."""
    for row in normalize_rows(rows or []):
        for value in row.values():
            if value is None:
                continue
            text = str(value)
            # Common procedure return styles: a plain UUID, JSON, or text containing a UUID.
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    for key in ("RUN_ID", "run_id", "runId"):
                        if parsed.get(key):
                            return str(parsed[key])
            except Exception:
                pass
            import re
            match = re.search(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", text)
            if match:
                return match.group(0)
    return None


def latest_run_id_for_workflow(workflow_id, active_only=False):
    """Return latest RUN_ID for a workflow.

    active_only=True is intentionally used by the run-lock path so we never attach
    a new UI lock to an old terminal run id. That old-terminal attachment was the
    reason a freshly-started workflow could jump back to its previous saved status.
    """
    h_types = describe_table(config.T_HISTORY)
    order_expr = "COALESCE(REQUESTED_AT, START_TIME, END_TIME)" if "REQUESTED_AT" in h_types else "COALESCE(START_TIME, END_TIME)"
    active_filter = ""
    if active_only:
        active = ", ".join([f"'{s}'" for s in sorted(ACTIVE_RUN_STATUSES)])
        active_filter = f"AND UPPER(COALESCE(STATUS, '')) IN ({active})"
    try:
        rows = normalize_rows(_query(
            f"""
            SELECT RUN_ID
            FROM {config.T_HISTORY}
            WHERE WORKFLOW_ID = %(workflow_id)s
              {active_filter}
            ORDER BY {order_expr} DESC NULLS LAST, RUN_ID DESC
            LIMIT 1
            """,
            {"workflow_id": workflow_id},
        ))
        return str(rows[0].get("RUN_ID")) if rows and rows[0].get("RUN_ID") else None
    except Exception:
        return None


def _request_run_via_queue_insert(workflow_id, trigger_source="MANUAL", requested_by=None, skip_children=False, dbt_command_override=None):
    """Direct Streamlit-compatible queue insert path.

    This is the fallback path. It persists QUEUED in history and queue. The UI
    lock may show INITIATING/QUEUED immediately, but Snowflake still receives the
    same queue rows expected by the dispatcher.
    """
    run_id = str(uuid.uuid4())
    params = {
        "run_id": run_id,
        "workflow_id": workflow_id,
        "trigger_source": trigger_source,
        "requested_by": requested_by or "",
        "skip_children": bool(skip_children),
        "dbt_command_override": str(dbt_command_override or "").strip() or None,
    }

    with sf.connection(use_warehouse=True, include_context=True, force_service=True) as conn:
        cur = conn.cursor(DictCursor)
        try:
            h_types = _describe_table_with_cursor(cur, config.T_HISTORY)
            q_types = _describe_table_with_cursor(cur, config.T_QUEUE)

            h_cols = ["RUN_ID", "WORKFLOW_ID", "STATUS"]
            h_vals = ["%(run_id)s", "%(workflow_id)s", "'INITIATING'"]
            if "TRIGGER_SOURCE" in h_types:
                h_cols.append("TRIGGER_SOURCE")
                h_vals.append("%(trigger_source)s")
            if "REQUESTED_AT" in h_types:
                h_cols.append("REQUESTED_AT")
                h_vals.append("SYSDATE()")
            if "REQUESTED_BY" in h_types:
                h_cols.append("REQUESTED_BY")
                h_vals.append("%(requested_by)s" if requested_by else "CURRENT_USER()")
            if "UPDATED_AT" in h_types:
                h_cols.append("UPDATED_AT")
                h_vals.append("SYSDATE()")
            if "SKIP_CHILDREN" in h_types:
                h_cols.append("SKIP_CHILDREN")
                h_vals.append("%(skip_children)s")

            _fetch_with_cursor(cur, f"INSERT INTO {config.T_HISTORY} ({', '.join(h_cols)}) VALUES ({', '.join(h_vals)})", params)

            if "WORKFLOW_ID" not in q_types or "RUN_ID" not in q_types:
                raise RuntimeError(f"{config.T_QUEUE} must have WORKFLOW_ID and RUN_ID columns")

            q_cols = ["WORKFLOW_ID", "RUN_ID"]
            q_vals = ["%(workflow_id)s", "%(run_id)s"]
            if "STATUS" in q_types:
                q_cols.append("STATUS")
                q_vals.append("'QUEUED'")
            if "TRIGGER_SOURCE" in q_types:
                q_cols.append("TRIGGER_SOURCE")
                q_vals.append("%(trigger_source)s")
            if "REQUESTED_AT" in q_types:
                q_cols.append("REQUESTED_AT")
                q_vals.append("SYSDATE()")
            if "REQUESTED_BY" in q_types:
                q_cols.append("REQUESTED_BY")
                q_vals.append("%(requested_by)s" if requested_by else "CURRENT_USER()")
            if "SKIP_CHILDREN" in q_types:
                q_cols.append("SKIP_CHILDREN")
                q_vals.append("%(skip_children)s")
            if "DBT_COMMAND_OVERRIDE" in q_types:
                q_cols.append("DBT_COMMAND_OVERRIDE")
                q_vals.append("%(dbt_command_override)s")

            _fetch_with_cursor(cur, f"INSERT INTO {config.T_QUEUE} ({', '.join(q_cols)}) VALUES ({', '.join(q_vals)})", params)
        finally:
            cur.close()
    return run_id


def _request_run_via_procedure(workflow_id, trigger_source="MANUAL", requested_by=None):
    """Use the same stored-procedure path that the scheduler uses.

    This is the preferred/default path. A key safety rule: if the procedure does
    not return a RUN_ID, do not return an old terminal RUN_ID from history. That
    breaks the app-level lock cleanup and makes the UI look like the run vanished.
    """
    before_latest = latest_run_id_for_workflow(workflow_id, active_only=False)
    params = {
        "workflow_id": workflow_id,
        "trigger_source": trigger_source,
        "requested_by": requested_by,
    }
    rows = _execute(
        f"CALL {config.DB}.{config.SCHEMA}.SP_WORKFLOW_REQUEST_RUN(%(workflow_id)s, %(trigger_source)s, %(requested_by)s, 0, NULL)",
        params,
    )
    run_id = _extract_run_id_from_call_result(rows)
    if run_id:
        return run_id

    # Give the procedure a chance to write history, but only accept a new active
    # run id. Never attach the UI lock to an old SUCCESS/FAILED run.
    active_run_id = latest_run_id_for_workflow(workflow_id, active_only=True)
    if active_run_id and active_run_id != before_latest:
        return active_run_id
    return None


def request_run(workflow_id, trigger_source="MANUAL", requested_by=None, skip_children=False, dbt_command_override=None):
    """Create/start a manual workflow run.

    procedure = call SP_WORKFLOW_REQUEST_RUN first, then fallback to queue insert.
    queue = direct insert into WORKFLOW_HISTORY and WORKFLOW_RUN_QUEUE.
    """
    if dbt_command_override:
        validate_definition({"dbtCommand": dbt_command_override})
    mode = getattr(config, "KUMO_MANUAL_RUN_MODE", "queue")
    if mode == "procedure" and not skip_children and not dbt_command_override:
        try:
            run_id = _request_run_via_procedure(workflow_id, trigger_source, requested_by)
            if run_id:
                return run_id
        except Exception:
            # Fall back below. This keeps older environments working if the stored
            # procedure signature differs.
            pass

    return _request_run_via_queue_insert(workflow_id, trigger_source, requested_by, skip_children, dbt_command_override)


def task_name_for_workflow(workflow_id):
    return format_task_name(workflow_id, config.DB, config.SCHEMA)


def create_or_replace_sf_task(workflow_id, warehouse=None):
    warehouse = warehouse or config.DEFAULT_TASK_WAREHOUSE
    t_types = describe_table(config.T_TASKS)
    wf_types = describe_table(config.T_WORKFLOWS)

    sched_col = "SCHEDULE_CRON" if "SCHEDULE_CRON" in t_types else ("SCHEDULE" if "SCHEDULE" in t_types else None)
    tz_col = "SCHEDULE_TIMEZONE" if "SCHEDULE_TIMEZONE" in t_types else None
    task_enabled_col = "IS_ENABLED" if "IS_ENABLED" in t_types else None
    wf_enabled_expr = "w.IS_ENABLED" if "IS_ENABLED" in wf_types else "TRUE"

    if not sched_col:
        raise RuntimeError(f"{config.T_TASKS} must have SCHEDULE_CRON or SCHEDULE")

    row = _query(
        f"""
        SELECT
          t.{sched_col} AS CRON,
          {('t.' + tz_col) if tz_col else "'UTC'"} AS TZ,
          {('t.' + task_enabled_col) if task_enabled_col else 'TRUE'} AS SCHEDULE_ENABLED,
          {wf_enabled_expr} AS WORKFLOW_ENABLED
        FROM {config.T_TASKS} t
        JOIN {config.T_WORKFLOWS} w ON w.WORKFLOW_ID = t.WORKFLOW_ID
        WHERE t.WORKFLOW_ID = %(workflow_id)s
        """,
        {"workflow_id": workflow_id},
    )

    if not row:
        raise RuntimeError(f"No task/workflow row found for WORKFLOW_ID={workflow_id}")

    row = normalize_rows(row)[0]
    cron = (row.get("CRON") or "0 0 * * *").strip()
    tz = (row.get("TZ") or "UTC").strip()
    schedule_enabled = bool(row.get("SCHEDULE_ENABLED"))
    workflow_enabled = bool(row.get("WORKFLOW_ENABLED"))

    task_fqn = task_name_for_workflow(workflow_id)
    scheduler_fqn = f"{task_fqn}_SCHEDULER"

    try:
        _execute(f"DROP TASK IF EXISTS {task_fqn}")
    except Exception:
        pass

    if not schedule_enabled:
        _execute(f"DROP TASK IF EXISTS {scheduler_fqn}")
        return

    ddl = f"""
    CREATE OR REPLACE TASK {scheduler_fqn}
      WAREHOUSE = {warehouse}
      SCHEDULE = 'USING CRON {sql_escape(cron)} {sql_escape(tz)}'
      USER_TASK_TIMEOUT_MS = 21600000
    AS
      CALL {config.DB}.{config.SCHEMA}.SP_WORKFLOW_REQUEST_RUN('{sql_escape(workflow_id)}', 'SCHEDULED', NULL, 0, NULL)
    """
    _execute(ddl)
    # Saving an enabled schedule must activate its native Snowflake task.
    _execute(f"ALTER TASK {scheduler_fqn} {'RESUME' if workflow_enabled else 'SUSPEND'}")


def _ensure_json_array_str(value):
    if value is None:
        return "[]"
    if isinstance(value, list):
        return json.dumps([str(x).strip() for x in value if str(x).strip()])
    s = str(value).strip()
    if not s:
        return "[]"
    if s.startswith("[") and "'" in s and '"' not in s:
        s = s.replace("'", '"')
    parsed = json.loads(s)
    if not isinstance(parsed, list):
        raise ValueError("Expected JSON array")
    return json.dumps([str(x).strip() for x in parsed if str(x).strip()])


def upsert_task(workflow_id, schedule_cron, schedule_timezone, schedule_enabled, on_success_json=None, on_fail_json=None):
    t_types = describe_table(config.T_TASKS)
    sched_col = "SCHEDULE_CRON" if "SCHEDULE_CRON" in t_types else ("SCHEDULE" if "SCHEDULE" in t_types else None)
    tz_col = "SCHEDULE_TIMEZONE" if "SCHEDULE_TIMEZONE" in t_types else None
    enabled_col = "IS_ENABLED" if "IS_ENABLED" in t_types else None

    if not sched_col:
        raise RuntimeError(f"{config.T_TASKS} must have SCHEDULE_CRON or SCHEDULE")

    on_success_json = _ensure_json_array_str(on_success_json)
    on_fail_json = _ensure_json_array_str(on_fail_json)
    exists = _query(f"SELECT COUNT(*) AS CNT FROM {config.T_TASKS} WHERE WORKFLOW_ID = %(workflow_id)s", {"workflow_id": workflow_id})[0]["CNT"] > 0

    if exists:
        sets = [f"{sched_col} = %(schedule_cron)s"]
        params = {"workflow_id": workflow_id, "schedule_cron": schedule_cron, "schedule_timezone": schedule_timezone, "on_success": on_success_json, "on_fail": on_fail_json}
        if tz_col:
            sets.append(f"{tz_col} = %(schedule_timezone)s")
        if enabled_col:
            sets.append(f"{enabled_col} = {'TRUE' if schedule_enabled else 'FALSE'}")
        if "ON_SUCCESS" in t_types:
            sets.append("ON_SUCCESS = PARSE_JSON(%(on_success)s)")
        if "ON_FAIL" in t_types:
            sets.append("ON_FAIL = PARSE_JSON(%(on_fail)s)")
        _execute(f"UPDATE {config.T_TASKS} SET {', '.join(sets)} WHERE WORKFLOW_ID = %(workflow_id)s", params)
    else:
        cols = ["WORKFLOW_ID", sched_col]
        vals = ["%(workflow_id)s", "%(schedule_cron)s"]
        params = {"workflow_id": workflow_id, "schedule_cron": schedule_cron, "schedule_timezone": schedule_timezone, "on_success": on_success_json, "on_fail": on_fail_json}
        if tz_col:
            cols.append(tz_col); vals.append("%(schedule_timezone)s")
        if enabled_col:
            cols.append(enabled_col); vals.append("TRUE" if schedule_enabled else "FALSE")
        if "ON_SUCCESS" in t_types:
            cols.append("ON_SUCCESS"); vals.append("PARSE_JSON(%(on_success)s)")
        if "ON_FAIL" in t_types:
            cols.append("ON_FAIL"); vals.append("PARSE_JSON(%(on_fail)s)")
        # Snowflake does not allow PARSE_JSON(...) as an expression in a VALUES
        # row. SELECT accepts the function and still binds every value safely.
        _execute(f"INSERT INTO {config.T_TASKS} ({', '.join(cols)}) SELECT {', '.join(vals)}", params)

    create_or_replace_sf_task(workflow_id)


def _workflow_payload_defaults(payload):
    wtype = str(payload.get("workflowType") or payload.get("WORKFLOW_TYPE") or "DBT").strip().upper()
    if wtype not in ("DBT", "SQL"):
        wtype = "DBT"
    return {
        "workflowName": str(payload.get("workflowName") or "").strip(),
        "workflowGroup": str(payload.get("workflowGroup") or "").strip(),
        "workflowType": wtype,
        "workflowEnabled": bool(payload.get("workflowEnabled", True)),
        "description": str(payload.get("description") or "").strip(),
        "dbtCommand": str(payload.get("dbtCommand") or "").strip(),
        "sqlCommand": str(payload.get("sqlCommand") or "").strip(),
        "dbtTarget": str(payload.get("dbtTarget") or DBT_TARGET_TEMPLATE).strip(),
        "dbtWorkspace": str(payload.get("dbtWorkspace") or "").strip(),
        "dbtProjectFqn": str(payload.get("dbtProjectFqn") or DBT_PROJECT_TEMPLATE).strip(),
        "scheduleCron": str(payload.get("scheduleCron") or "0 0 * * *").strip(),
        "scheduleTimezone": str(payload.get("scheduleTimezone") or "UTC").strip(),
        "taskEnabled": bool(payload.get("taskEnabled", False)),
        "onSuccess": payload.get("onSuccess") or [],
        "onFail": payload.get("onFail") or [],
        "notifications": payload.get("notifications") or {},
    }


def insert_workflow(payload):
    wf_types = describe_table(config.T_WORKFLOWS)
    t_types = describe_table(config.T_TASKS)
    data = _workflow_payload_defaults(payload)
    validate_definition(data)
    workflow_id = str(uuid.uuid4())

    if not data["workflowName"]:
        raise ValueError("Workflow name is required")
    if data["workflowType"] == "DBT" and not data["dbtCommand"]:
        raise ValueError("DBT workflow requires dbtCommand")
    if data["workflowType"] == "SQL" and not data["sqlCommand"]:
        raise ValueError("SQL workflow requires sqlCommand")

    cols = ["WORKFLOW_ID", "WORKFLOW_NAME", "WORKFLOW_GROUP", "IS_ENABLED"]
    vals = ["%(workflow_id)s", "%(workflow_name)s", "%(workflow_group)s", "TRUE" if data["workflowEnabled"] else "FALSE"]
    params = {
        "workflow_id": workflow_id,
        "workflow_name": data["workflowName"],
        "workflow_group": data["workflowGroup"],
        "workflow_type": data["workflowType"],
        "description": data["description"],
        "dbt_command": data["dbtCommand"] if data["workflowType"] == "DBT" else "",
        "sql_command": data["sqlCommand"] if data["workflowType"] == "SQL" else None,
        "dbt_target": data["dbtTarget"] if data["workflowType"] == "DBT" else None,
        "dbt_workspace": data["dbtWorkspace"] if data["workflowType"] == "DBT" else None,
        "dbt_project_fqn": data["dbtProjectFqn"] if data["workflowType"] == "DBT" else None,
    }
    if "WORKFLOW_TYPE" in wf_types:
        cols.append("WORKFLOW_TYPE"); vals.append("%(workflow_type)s")
    if "DBT_COMMAND" in wf_types:
        cols.append("DBT_COMMAND"); vals.append("%(dbt_command)s")
    if "SQL_COMMAND" in wf_types:
        cols.append("SQL_COMMAND"); vals.append("%(sql_command)s")
    if "DESCRIPTION" in wf_types:
        cols.append("DESCRIPTION"); vals.append("%(description)s")
    if "DBT_TARGET" in wf_types:
        cols.append("DBT_TARGET"); vals.append("%(dbt_target)s")
    if "DBT_WORKSPACE" in wf_types:
        cols.append("DBT_WORKSPACE"); vals.append("%(dbt_workspace)s")
    if "DBT_PROJECT_FQN" in wf_types:
        cols.append("DBT_PROJECT_FQN"); vals.append("%(dbt_project_fqn)s")

    _execute(f"INSERT INTO {config.T_WORKFLOWS} ({', '.join(cols)}) VALUES ({', '.join(vals)})", params)
    upsert_task(workflow_id, data["scheduleCron"], data["scheduleTimezone"], data["taskEnabled"], data["onSuccess"], data["onFail"])
    save_notifications(workflow_id, data["notifications"])
    return workflow_id


def update_workflow_detail(workflow_id, payload):
    wf_types = describe_table(config.T_WORKFLOWS)
    data = _workflow_payload_defaults(payload)
    validate_definition(data)

    if not data["workflowName"]:
        raise ValueError("Workflow name is required")
    if data["workflowType"] == "DBT" and not data["dbtCommand"]:
        raise ValueError("DBT workflow requires dbtCommand")
    if data["workflowType"] == "SQL" and not data["sqlCommand"]:
        raise ValueError("SQL workflow requires sqlCommand")
    if not data["workflowEnabled"]:
        data["taskEnabled"] = False

    sets = [
        "WORKFLOW_NAME = %(workflow_name)s",
        "WORKFLOW_GROUP = %(workflow_group)s",
        f"IS_ENABLED = {'TRUE' if data['workflowEnabled'] else 'FALSE'}",
    ]
    params = {
        "workflow_id": workflow_id,
        "workflow_name": data["workflowName"],
        "workflow_group": data["workflowGroup"],
        "workflow_type": data["workflowType"],
        "description": data["description"],
        "dbt_command": data["dbtCommand"] if data["workflowType"] == "DBT" else "",
        "sql_command": data["sqlCommand"] if data["workflowType"] == "SQL" else None,
        "dbt_target": data["dbtTarget"] if data["workflowType"] == "DBT" else None,
        "dbt_workspace": data["dbtWorkspace"] if data["workflowType"] == "DBT" else None,
        "dbt_project_fqn": data["dbtProjectFqn"] if data["workflowType"] == "DBT" else None,
    }
    if "WORKFLOW_TYPE" in wf_types:
        sets.append("WORKFLOW_TYPE = %(workflow_type)s")
    if "DESCRIPTION" in wf_types:
        sets.append("DESCRIPTION = %(description)s")
    if "DBT_COMMAND" in wf_types:
        sets.append("DBT_COMMAND = %(dbt_command)s")
    if "SQL_COMMAND" in wf_types:
        sets.append("SQL_COMMAND = %(sql_command)s")
    if "DBT_TARGET" in wf_types:
        sets.append("DBT_TARGET = %(dbt_target)s")
    if "DBT_WORKSPACE" in wf_types:
        sets.append("DBT_WORKSPACE = %(dbt_workspace)s")
    if "DBT_PROJECT_FQN" in wf_types:
        sets.append("DBT_PROJECT_FQN = %(dbt_project_fqn)s")
    if "UPDATED_AT" in wf_types:
        sets.append("UPDATED_AT = SYSDATE()")
    if "UPDATED_BY" in wf_types:
        sets.append("UPDATED_BY = CURRENT_USER()")

    _execute(f"UPDATE {config.T_WORKFLOWS} SET {', '.join(sets)} WHERE WORKFLOW_ID = %(workflow_id)s", params)
    upsert_task(workflow_id, data["scheduleCron"], data["scheduleTimezone"], data["taskEnabled"], data["onSuccess"], data["onFail"])
    save_notifications(workflow_id, data["notifications"])
    return get_workflow_detail(workflow_id)


def save_notifications(workflow_id, notifications):
    if not object_exists(config.T_NOTIFICATIONS):
        return
    n = notifications or {}
    params = {
        "workflow_id": workflow_id,
        "on_success_email": bool(n.get("onSuccessEmail", False)),
        "on_fail_email": bool(n.get("onFailEmail", True)),
        "success_group": str(n.get("successGroup") or ""),
        "fail_group": str(n.get("failGroup") or ""),
        "email_integration": str(n.get("emailIntegration") or "MY_EMAIL_INT"),
        "environment": str(n.get("environment") or "PROD"),
    }
    _execute(
        f"""
        MERGE INTO {config.T_NOTIFICATIONS} t
        USING (
          SELECT %(workflow_id)s AS WF_ID,
                 %(on_success_email)s AS OSE,
                 %(on_fail_email)s AS OFE,
                 %(success_group)s AS SR,
                 %(fail_group)s AS FR,
                 %(email_integration)s AS EI,
                 %(environment)s AS ENV
        ) s
        ON t.WORKFLOW_ID = s.WF_ID
        WHEN MATCHED THEN UPDATE SET
          ON_SUCCESS_EMAIL = s.OSE,
          ON_FAIL_EMAIL = s.OFE,
          SUCCESS_GROUP = s.SR,
          FAIL_GROUP = s.FR,
          EMAIL_INTEGRATION = s.EI,
          ENVIRONMENT = s.ENV,
          UPDATED_AT = SYSDATE()
        WHEN NOT MATCHED THEN INSERT
          (WORKFLOW_ID, ON_SUCCESS_EMAIL, ON_FAIL_EMAIL, SUCCESS_GROUP, FAIL_GROUP, EMAIL_INTEGRATION, ENVIRONMENT)
          VALUES (s.WF_ID, s.OSE, s.OFE, s.SR, s.FR, s.EI, s.ENV)
        """,
        params,
    )


def _admin_query(sql, params=None):
    """Use service context for app administration reads.

    The monitor itself can run under caller rights, but edit dialogs and action
    metadata should not hang or fail just because the browser user's role lacks
    metadata visibility on helper tables such as notifications or email groups.
    """
    if hasattr(sf, "query_service"):
        return sf.query_service(sql, params or {}, use_warehouse=True, include_context=True)
    return _query(sql, params or {})


def _admin_execute(sql, params=None):
    if hasattr(sf, "execute_service"):
        return sf.execute_service(sql, params or {}, use_warehouse=True, include_context=True)
    return _execute(sql, params or {})


def get_workflow_detail(workflow_id):
    """Return all data needed by the Edit Workflow modal.

    Performance note:
    The first implementation used _admin_query() for each lookup. In SPCS that
    means opening several Snowflake connections for one modal load, which made
    the Edit dialog take 15-25 seconds. This version opens one service-context
    connection and executes the small lookup queries sequentially on that same
    session.
    """

    def fetch(cur, sql, params=None, required=False):
        try:
            cur.execute(sql, params or {})
            return normalize_rows(cur.fetchall())
        except Exception:
            if required:
                raise
            return []

    with sf.connection(use_warehouse=True, include_context=True, force_service=True) as conn:
        cur = conn.cursor(DictCursor)
        try:
            wf_rows = fetch(
                cur,
                f"SELECT * FROM {config.T_WORKFLOWS} WHERE WORKFLOW_ID = %(workflow_id)s",
                {"workflow_id": workflow_id},
                required=True,
            )
            if not wf_rows:
                raise ValueError("Workflow not found")

            task_rows = fetch(
                cur,
                f"SELECT * FROM {config.T_TASKS} WHERE WORKFLOW_ID = %(workflow_id)s",
                {"workflow_id": workflow_id},
            )

            notif_rows = fetch(
                cur,
                f"SELECT * FROM {config.T_NOTIFICATIONS} WHERE WORKFLOW_ID = %(workflow_id)s",
                {"workflow_id": workflow_id},
            )

            # Options are needed for on-success/on-fail dependencies. Keep this
            # in the same connection to avoid a separate SPCS OAuth handshake.
            option_rows = fetch(
                cur,
                f"""
                SELECT WORKFLOW_ID, WORKFLOW_GROUP, WORKFLOW_NAME
                FROM {config.T_WORKFLOWS}
                ORDER BY WORKFLOW_GROUP, WORKFLOW_NAME
                """,
            )

            email_group_rows = fetch(
                cur,
                f"SELECT GROUP_NAME FROM {config.T_EMAIL_GROUPS} ORDER BY GROUP_NAME",
            )
        finally:
            cur.close()

    wf = wf_rows[0]
    task = task_rows[0] if task_rows else {}
    notif = notif_rows[0] if notif_rows else {}
    email_groups = [r.get("GROUP_NAME") for r in email_group_rows if r.get("GROUP_NAME")]

    return {
        "workflowId": workflow_id,
        "workflowName": wf.get("WORKFLOW_NAME") or "",
        "workflowGroup": wf.get("WORKFLOW_GROUP") or "",
        "workflowType": wf.get("WORKFLOW_TYPE") or "DBT",
        "workflowEnabled": bool(wf.get("IS_ENABLED", True)),
        "description": wf.get("DESCRIPTION") or "",
        "dbtCommand": wf.get("DBT_COMMAND") or "",
        "sqlCommand": wf.get("SQL_COMMAND") or "",
        "dbtProjectFqn": wf.get("DBT_PROJECT_FQN") or "",
        "dbtTarget": wf.get("DBT_TARGET") or "",
        "dbtWorkspace": wf.get("DBT_WORKSPACE") or "",
        "scheduleCron": task.get("SCHEDULE_CRON") or task.get("SCHEDULE") or "0 0 * * *",
        "scheduleTimezone": task.get("SCHEDULE_TIMEZONE") or "UTC",
        "taskEnabled": bool(task.get("IS_ENABLED", False)) if task else False,
        "onSuccess": parse_variant_array(task.get("ON_SUCCESS")),
        "onFail": parse_variant_array(task.get("ON_FAIL")),
        "notifications": {
            "onSuccessEmail": bool(notif.get("ON_SUCCESS_EMAIL", False)),
            "onFailEmail": bool(notif.get("ON_FAIL_EMAIL", True)),
            "successGroup": notif.get("SUCCESS_GROUP") or "",
            "failGroup": notif.get("FAIL_GROUP") or "",
            "emailIntegration": notif.get("EMAIL_INTEGRATION") or "MY_EMAIL_INT",
            "environment": notif.get("ENVIRONMENT") or "PROD",
        },
        "workflowOptions": [
            {
                "workflowId": r.get("WORKFLOW_ID"),
                "label": f"{r.get('WORKFLOW_GROUP') or 'Ungrouped'} / {r.get('WORKFLOW_NAME') or ''}",
            }
            for r in option_rows
            if r.get("WORKFLOW_ID") != workflow_id
        ],
        "emailGroups": email_groups,
    }

def toggle_workflow(workflow_id, enabled):
    _execute(
        f"UPDATE {config.T_WORKFLOWS} SET IS_ENABLED = {'TRUE' if enabled else 'FALSE'} WHERE WORKFLOW_ID = %(workflow_id)s",
        {"workflow_id": workflow_id},
    )
    if not enabled:
        _execute(
            f"UPDATE {config.T_TASKS} SET IS_ENABLED = FALSE WHERE WORKFLOW_ID = %(workflow_id)s",
            {"workflow_id": workflow_id},
        )
    create_or_replace_sf_task(workflow_id)
    return {"workflowId": workflow_id, "workflowEnabled": enabled}


def toggle_schedule(workflow_id, enabled):
    if enabled:
        wf = normalize_rows(_query(f"SELECT IS_ENABLED FROM {config.T_WORKFLOWS} WHERE WORKFLOW_ID = %(workflow_id)s", {"workflow_id": workflow_id}))
        if wf and not bool(wf[0].get("IS_ENABLED")):
            raise ValueError("Cannot enable schedule when workflow is disabled")
    row = normalize_rows(_query(f"SELECT * FROM {config.T_TASKS} WHERE WORKFLOW_ID = %(workflow_id)s", {"workflow_id": workflow_id}))
    task = row[0] if row else {}
    upsert_task(
        workflow_id,
        task.get("SCHEDULE_CRON") or task.get("SCHEDULE") or "0 0 * * *",
        task.get("SCHEDULE_TIMEZONE") or "UTC",
        enabled,
        parse_variant_array(task.get("ON_SUCCESS")),
        parse_variant_array(task.get("ON_FAIL")),
    )
    return {"workflowId": workflow_id, "taskEnabled": enabled}


def delete_workflow(workflow_id):
    for table in [config.T_QUEUE, config.T_HISTORY, config.T_TASKS, config.T_WORKFLOWS]:
        if object_exists(table):
            _execute(f"DELETE FROM {table} WHERE WORKFLOW_ID = %(workflow_id)s", {"workflow_id": workflow_id})
    for task_fqn in [task_name_for_workflow(workflow_id), f"{task_name_for_workflow(workflow_id)}_SCHEDULER"]:
        try:
            _execute(f"DROP TASK IF EXISTS {task_fqn}")
        except Exception:
            pass
    return {"workflowId": workflow_id, "deleted": True}


def clone_workflow(workflow_id):
    detail = get_workflow_detail(workflow_id)
    detail["workflowName"] = f"{detail['workflowName']} (copy)"
    detail["workflowEnabled"] = False
    detail["taskEnabled"] = False
    new_id = insert_workflow(detail)
    return get_workflow_detail(new_id)


def load_dag_run(workflow_id, run_id=None):
    workflow_rows = normalize_rows(_query(
        f"""
        SELECT DBT_COMMAND
        FROM {config.T_WORKFLOWS}
        WHERE WORKFLOW_ID = %(workflow_id)s
        LIMIT 1
        """,
        {"workflow_id": workflow_id},
    ))
    dbt_command = workflow_rows[0].get("DBT_COMMAND") if workflow_rows else ""
    run_filter = "AND RUN_ID = %(run_id)s" if run_id else ""
    params = {"workflow_id": workflow_id}
    if run_id:
        params["run_id"] = run_id
    h = normalize_rows(_query(
        f"""
        SELECT RUN_ID, STATUS
        FROM {config.T_HISTORY}
        WHERE WORKFLOW_ID = %(workflow_id)s
          AND UPPER(COALESCE(STATUS, '')) IN (
            'INITIATING','QUEUED','PENDING','REQUESTED','SCHEDULED','STARTING',
            'RUNNING','IN_PROGRESS','EXECUTING','SUCCESS','SUCCEEDED','FAILED',
            'FAILURE','ERROR','COMPLETED','OK','CANCELLED','CANCELED','SKIPPED'
          )
          {run_filter}
        ORDER BY COALESCE(REQUESTED_AT, START_TIME, END_TIME) DESC NULLS LAST, RUN_ID DESC
        LIMIT 1
        """,
        params,
    ))
    if not h:
        return {"workflowId": workflow_id, "dbtCommand": dbt_command or "", "run": None, "nodes": [], "edges": [], "errors": []}
    run = h[0]
    run_id = run.get("RUN_ID")
    progress_rows = []
    test_rows = []
    errors = []
    if config.MODEL_PROGRESS_TABLE:
        try:
            progress_rows = normalize_rows(_query(
                f"""
                SELECT MODEL_NAME, MODEL_NAME_PARENT, TYPE, PROGRESS,
                       PROGRESS_DTTM, STARTED_DTTM, FINISHED_DTTM, STATUS
                FROM {config.MODEL_PROGRESS_TABLE}
                WHERE RUN_ID = %(run_id)s
                ORDER BY COALESCE(STARTED_DTTM, PROGRESS_DTTM), MODEL_NAME
                """,
                {"run_id": run_id},
            ))
        except Exception:
            progress_rows = []
    if config.TEST_PROGRESS_TABLE:
        try:
            test_rows = normalize_rows(_query(
                f"""
                SELECT MODEL_NAME, MODEL_NAME_PARENT, TYPE, PROGRESS,
                       PROGRESS_DTTM, STARTED_DTTM, FINISHED_DTTM, STATUS
                FROM {config.TEST_PROGRESS_TABLE}
                WHERE RUN_ID = %(run_id)s
                ORDER BY COALESCE(STARTED_DTTM, PROGRESS_DTTM), MODEL_NAME
                """,
                {"run_id": run_id},
            ))
        except Exception:
            test_rows = []
    if config.RUN_LOG_TABLE:
        try:
            errors = normalize_rows(_query(
                f"""
                SELECT LOG_DTTM, ORIGIN, MESSAGE
                FROM {config.RUN_LOG_TABLE}
                WHERE RUN_ID = %(run_id)s
                  AND (
                    UPPER(COALESCE(TYPE, '')) IN ('ERROR', 'FAILED', 'FAILURE', 'FATAL')
                    OR UPPER(COALESCE(MESSAGE, '')) LIKE %(error_pattern)s
                  )
                ORDER BY LOG_DTTM
                """,
                {"run_id": run_id, "error_pattern": "%ERROR%"},
            ))
        except Exception:
            errors = []

    return build_progress_dag(workflow_id, dbt_command, run, progress_rows, test_rows, errors)


def build_progress_dag(workflow_id, dbt_command, run, progress_rows, test_rows, errors):
    """Render supplied run-scoped telemetry without reading engine state."""
    error_models = {str(e.get("ORIGIN")) for e in errors if e.get("ORIGIN")}
    terminal_progress_states = {"FINISHED", "SKIPPED"}
    model_dag_complete = bool(progress_rows) and all(
        str(row.get("PROGRESS") or "QUEUED").upper() in terminal_progress_states
        for row in progress_rows
    )
    tests_by_model = {}
    # TEST_PROGRESS rows can be created in QUEUED state before the model DAG is
    # complete. Do not present those placeholders as passed test results.
    completed_test_rows = [
        test for test in test_rows
        if model_dag_complete and str(test.get("PROGRESS") or "QUEUED").upper() in terminal_progress_states
    ]
    for test in completed_test_rows:
        related = parse_variant_array(test.get("MODEL_NAME_PARENT"))
        if not related:
            related = str(test.get("MODEL_NAME_PARENT") or "").split(";")
        for related_model in related:
            key = str(related_model or "").strip()
            if key:
                tests_by_model.setdefault(key, []).append(test)

    nodes = []
    edges = []
    seen_edges = set()
    for row in progress_rows:
        model = str(row.get("MODEL_NAME") or "")
        parent_value = row.get("MODEL_NAME_PARENT")
        parents = parse_variant_array(parent_value)
        if not parents:
            parents = str(parent_value or "").split(";")
        status = str(row.get("STATUS") or "UNKNOWN").upper()
        progress_state = str(row.get("PROGRESS") or "QUEUED").upper()
        model_tests = tests_by_model.get(model, [])
        failed_tests = sum(str(test.get("STATUS") or "").upper() in ("FAILED", "FAILURE", "ERROR") for test in model_tests)
        warning_tests = sum(
            str(test.get("STATUS") or "").upper() in ("WARNING", "WARN", "VARNING")
            for test in model_tests
        )
        if progress_state == "QUEUED":
            display_status = "QUEUED"
        elif progress_state == "STARTED":
            display_status = "RUNNING"
        elif progress_state == "SKIPPED":
            display_status = "SKIPPED"
        elif failed_tests or status == "ERROR":
            display_status = "ERROR"
        elif warning_tests or status in ("WARNING", "WARN", "VARNING"):
            display_status = "WARNING"
        else:
            display_status = status
        nodes.append({
            "id": model,
            "label": _short_model_name(model),
            "status": "ERROR" if model in error_models else display_status,
            "modelStatus": status,
            "type": row.get("TYPE"),
            "progress": row.get("PROGRESS"),
            "startedAt": row.get("STARTED_DTTM"),
            "finishedAt": row.get("FINISHED_DTTM"),
            "testsTotal": len(model_tests),
            "testsFailed": failed_tests,
            "testsWarning": warning_tests,
        })
        for parent_value in parents:
            parent = str(parent_value or "").strip()
            if not parent or parent == model or parent.lower() in ("none", "null"):
                continue
            key = (parent, model)
            if key not in seen_edges:
                seen_edges.add(key)
                edges.append({"source": parent, "target": model})
    return {
        "workflowId": workflow_id,
        "dbtCommand": dbt_command or "",
        "run": run,
        "nodes": nodes,
        "edges": edges,
        "tests": completed_test_rows,
        "testsPending": max(0, len(test_rows) - len(completed_test_rows)),
        "modelDagComplete": model_dag_complete,
        "errors": errors,
    }


def _short_model_name(model):
    parts = str(model or "").replace("EDV__", "").replace("SDL_", "").split("__")
    short = parts[-1] if parts else str(model or "")
    return short[:32]


def resolve_workflow_command(definition, run_id=None):
    """Read environment parameters and resolve a command without executing it."""
    rows = normalize_rows(_query(
        f"CALL {config.APP_NAMESPACE}.SP_RESOLVE_WORKFLOW_COMMAND(PARSE_JSON(%(definition)s), %(run_id)s)",
        {"definition": json.dumps({key: definition.get(key) for key in
                                  ("workflowType", "jobType", "sqlCommand", "dbtCommand", "dbtProjectFqn", "dbtTarget")}),
         "run_id": run_id},
    ))
    result = next(iter(rows[0].values())) if rows else None
    if isinstance(result, str):
        result = json.loads(result)
    if not isinstance(result, dict):
        raise ValueError("Could not resolve the workflow command")
    if not result.get("ok"):
        raise ValueError(result.get("error", "Could not resolve the workflow command"))
    return result


_ANSI_ESCAPE_RE = re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]')


def _dbt_preview_selection(command):
    try:
        tokens = shlex.split(str(command or ""))
    except ValueError as exc:
        raise ValueError(f"Invalid DBT command: {exc}") from exc
    if tokens and tokens[0].lower() == "dbt":
        tokens.pop(0)
    if tokens and tokens[0].lower() in {"build", "run", "test"}:
        tokens.pop(0)

    selectors = []
    selecting = False
    options_with_value = {"--exclude", "-x", "--selector", "--state", "--defer-state"}
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in {"-s", "--select"}:
            selecting = True
            index += 1
            continue
        if token.startswith("-"):
            selecting = False
            index += 2 if token in options_with_value and index + 1 < len(tokens) else 1
            continue
        if selecting:
            selectors.append(token)
        index += 1
    if not selectors:
        raise ValueError("The workflow has no DBT selections to preview.")
    return selectors


def _parse_dbt_list_stdout(stdout):
    resources = []
    for raw_line in _ANSI_ESCAPE_RE.sub("", str(stdout or "")).splitlines():
        start = raw_line.find("{")
        if start < 0:
            continue
        try:
            value = json.loads(raw_line[start:])
        except (TypeError, json.JSONDecodeError):
            continue
        if isinstance(value, dict) and value.get("unique_id") and value.get("resource_type"):
            resources.append(value)
    return resources


def load_dag_preview(workflow_id, dbt_command_override=None):
    """Resolve a DBT selection without creating workflow history/progress rows."""
    rows = normalize_rows(_query(
        f"""
        SELECT WORKFLOW_ID, WORKFLOW_NAME, WORKFLOW_TYPE, DBT_COMMAND,
               DBT_PROJECT_FQN, DBT_TARGET
        FROM {config.T_WORKFLOWS}
        WHERE WORKFLOW_ID = %(workflow_id)s
        LIMIT 1
        """,
        {"workflow_id": workflow_id},
    ))
    if not rows:
        raise ValueError("Workflow not found.")
    return preview_dbt_definition(rows[0], dbt_command_override)


def preview_dbt_definition(workflow, dbt_command_override=None):
    """Resolve a saved DBT definition with dbt list; never execute its models."""
    if str(workflow.get("WORKFLOW_TYPE") or "").upper() != "DBT":
        raise ValueError("DAG preview is only available for DBT workflows.")

    resolved = resolve_workflow_command({
        "workflowType": "DBT", "dbtProjectFqn": workflow.get("DBT_PROJECT_FQN"),
        "dbtTarget": workflow.get("DBT_TARGET"),
        "dbtCommand": str(dbt_command_override or "").strip() or workflow.get("DBT_COMMAND"),
    })
    project_fqn = resolved["dbtProjectFqn"]
    selectors = _dbt_preview_selection(resolved["dbtCommand"])
    target = resolved["dbtTarget"]
    args = ["list", "--select", *selectors, "--output", "json"]
    if target:
        args.extend(["--target", target])
    args.extend(["--vars", json.dumps(resolved["dbtVars"])])
    args_text = shlex.join(args).replace("'", "''")
    sql = f"EXECUTE DBT PROJECT {project_fqn} ARGS = '{args_text}' WRITEBACK = FALSE"

    with sf.connection(use_warehouse=True, include_context=True, force_service=True) as conn:
        cur = conn.cursor(DictCursor)
        try:
            cur.execute("ALTER SESSION SET STATEMENT_TIMEOUT_IN_SECONDS = 180", timeout=180)
            cur.execute(sql, timeout=180)
            result_rows = normalize_rows(cur.fetchall())
        finally:
            cur.close()
    result = result_rows[0] if result_rows else {}
    if result.get("SUCCESS") is False or str(result.get("SUCCESS") or "").lower() == "false":
        raise RuntimeError(str(result.get("EXCEPTION") or "DBT could not resolve the selection."))

    resources = _parse_dbt_list_stdout(result.get("STDOUT"))
    models = [item for item in resources if item.get("resource_type") == "model"]
    tests = [item for item in resources if item.get("resource_type") == "test"]
    model_ids = {str(item.get("unique_id")) for item in models}
    tests_by_model = {}
    for test in tests:
        for dependency in (test.get("depends_on") or {}).get("nodes") or []:
            tests_by_model[dependency] = tests_by_model.get(dependency, 0) + 1

    nodes = []
    edges = []
    seen_edges = set()
    for model in models:
        model_id = str(model.get("unique_id"))
        model_config = model.get("config") if isinstance(model.get("config"), dict) else {}
        nodes.append({
            "id": model_id,
            "label": model.get("alias") or model.get("name") or model_id,
            "path": model.get("original_file_path") or "",
            "materialization": model_config.get("materialized") or "model",
            "tests": tests_by_model.get(model_id, 0),
        })
        for parent in (model.get("depends_on") or {}).get("nodes") or []:
            edge_key = (str(parent), model_id)
            if parent in model_ids and edge_key not in seen_edges:
                seen_edges.add(edge_key)
                edges.append({"source": edge_key[0], "target": edge_key[1]})
    return {
        "workflowId": workflow.get("WORKFLOW_ID"),
        "workflowName": workflow.get("WORKFLOW_NAME"),
        "selection": selectors,
        "projectFqn": project_fqn,
        "target": target,
        "nodes": nodes,
        "edges": edges,
        "modelCount": len(nodes),
        "testCount": len(tests),
    }
