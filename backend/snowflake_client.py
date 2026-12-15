from contextlib import contextmanager
from contextvars import ContextVar
import os
import re
import time

import snowflake.connector
from snowflake.connector import DictCursor

import config
from activity_log import activity_journal

SPCS_TOKEN_FILE = "/snowflake/session/token"
_SAFE_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")
_ingress_user_token = ContextVar("sf_ingress_user_token", default=None)
_scoped_connection = ContextVar("sf_scoped_connection", default=None)
_scoped_connection_key = ContextVar("sf_scoped_connection_key", default=None)
_query_tag = ContextVar("sf_query_tag", default="KUMO_MONITOR_APP")


def _sql_summary(sql):
    value = re.sub(r"'(?:''|[^'])*'", "'?'", str(sql or ""))
    return re.sub(r"\s+", " ", value).strip()[:500]


class _TrackedCursor:
    def __init__(self, cursor):
        self._cursor = cursor

    def execute(self, sql, params=None, *args, **kwargs):
        summary = _sql_summary(sql)
        operation = (summary.split(" ", 1)[0] if summary else "SQL").upper()
        activity_id = activity_journal.start("DATABASE", operation, summary or operation, details={"queryTag": _query_tag.get()})
        try:
            self._cursor.execute(sql, params or {}, *args, **kwargs)
            activity_journal.finish(activity_id, details={"queryId": getattr(self._cursor, "sfqid", None)})
            return self
        except Exception as exc:
            activity_journal.finish(activity_id, status="FAILED", details={"queryId": getattr(self._cursor, "sfqid", None)}, error=exc)
            raise

    def executemany(self, sql, seqparams, *args, **kwargs):
        summary = _sql_summary(sql)
        activity_id = activity_journal.start("DATABASE", "EXECUTEMANY", summary or "EXECUTEMANY", details={"queryTag": _query_tag.get()})
        try:
            self._cursor.executemany(sql, seqparams, *args, **kwargs)
            activity_journal.finish(activity_id, details={"queryId": getattr(self._cursor, "sfqid", None)})
            return self
        except Exception as exc:
            activity_journal.finish(activity_id, status="FAILED", error=exc)
            raise

    def __iter__(self):
        return iter(self._cursor)

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class _TrackedConnection:
    def __init__(self, connection):
        self._connection = connection

    def cursor(self, *args, **kwargs):
        return _TrackedCursor(self._connection.cursor(*args, **kwargs))

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._connection.__exit__(exc_type, exc, tb)

    def __getattr__(self, name):
        return getattr(self._connection, name)


def set_ingress_user_token(token):
    """Store the Snowflake caller token for the current Flask request context."""
    token = str(token or "").strip() or None
    return _ingress_user_token.set(token)


def reset_ingress_user_token(token_handle):
    if token_handle is not None:
        _ingress_user_token.reset(token_handle)


def caller_token_present():
    return bool(_ingress_user_token.get())


@contextmanager
def query_tag(value):
    handle = _query_tag.set(str(value or "KUMO_MONITOR_APP")[:200])
    try:
        yield
    finally:
        _query_tag.reset(handle)


def _read_spcs_token():
    try:
        with open(SPCS_TOKEN_FILE, "r", encoding="utf-8") as token_file:
            token = token_file.read().strip()
            return token or None
    except FileNotFoundError:
        return None


def _is_spcs_configured():
    return bool(
        os.getenv("SNOWFLAKE_HOST")
        and os.getenv("SNOWFLAKE_ACCOUNT")
        and _read_spcs_token()
    )


def _is_password_configured():
    return bool(config.SNOWFLAKE_ACCOUNT and config.SNOWFLAKE_USER and config.SNOWFLAKE_PASSWORD)


def connection_mode():
    if _is_spcs_configured():
        return "spcs-caller-oauth" if caller_token_present() else "spcs-service-oauth"
    if _is_password_configured():
        return "password"
    return "not-configured"


def is_configured():
    return connection_mode() != "not-configured"


def _quote_identifier_path(identifier):
    parts = [p.strip() for p in str(identifier or "").split(".") if p.strip()]
    if not parts:
        return None
    quoted = []
    for part in parts:
        if _SAFE_IDENTIFIER.match(part):
            quoted.append(part)
        else:
            quoted.append('"' + part.replace('"', '""') + '"')
    return ".".join(quoted)


def _connection_kwargs(include_context=True, include_warehouse=True, force_service=False):
    """Build connector kwargs.

    include_context=False is used for /api/session because CURRENT_USER/CURRENT_ROLE
    should not require database/schema/warehouse privileges. This prevents a missing
    warehouse/caller grant from hiding the actual signed-in user.
    """
    mode = connection_mode()
    use_caller_token = (mode == "spcs-caller-oauth") and (not force_service)
    if mode == "not-configured":
        raise RuntimeError(
            "Snowflake connection is not configured. In SPCS, Snowflake must provide "
            "SNOWFLAKE_HOST, SNOWFLAKE_ACCOUNT and /snowflake/session/token. "
            "Outside SPCS, set SNOWFLAKE_ACCOUNT, SNOWFLAKE_USER and SNOWFLAKE_PASSWORD, "
            "or use KUMO_USE_MOCK=true."
        )

    if mode in ("spcs-service-oauth", "spcs-caller-oauth"):
        service_token = _read_spcs_token()
        ingress_user_token = _ingress_user_token.get() if use_caller_token else None
        token = f"{service_token}.{ingress_user_token}" if ingress_user_token else service_token
        kwargs = {
            "host": os.getenv("SNOWFLAKE_HOST"),
            "account": os.getenv("SNOWFLAKE_ACCOUNT"),
            "token": token,
            "authenticator": "oauth",
        }
        if include_context:
            if config.SNOWFLAKE_DATABASE:
                kwargs["database"] = config.SNOWFLAKE_DATABASE
            if config.SNOWFLAKE_SCHEMA:
                kwargs["schema"] = config.SNOWFLAKE_SCHEMA
        # In caller-rights mode, let Snowflake activate the caller's default role.
        # When force_service=True, use the service owner role path for audit writes.
        if (mode == "spcs-service-oauth" or force_service) and config.SNOWFLAKE_ROLE:
            kwargs["role"] = config.SNOWFLAKE_ROLE
    else:
        kwargs = {
            "account": config.SNOWFLAKE_ACCOUNT,
            "user": config.SNOWFLAKE_USER,
            "password": config.SNOWFLAKE_PASSWORD,
        }
        if config.SNOWFLAKE_PASSCODE:
            kwargs["passcode"] = config.SNOWFLAKE_PASSCODE
        if config.SNOWFLAKE_PASSCODE_IN_PASSWORD:
            kwargs["passcode_in_password"] = True
        if include_context:
            if config.SNOWFLAKE_DATABASE:
                kwargs["database"] = config.SNOWFLAKE_DATABASE
            if config.SNOWFLAKE_SCHEMA:
                kwargs["schema"] = config.SNOWFLAKE_SCHEMA
        if config.SNOWFLAKE_ROLE:
            kwargs["role"] = config.SNOWFLAKE_ROLE

    if include_warehouse and config.SNOWFLAKE_WAREHOUSE:
        kwargs["warehouse"] = config.SNOWFLAKE_WAREHOUSE

    kwargs["login_timeout"] = max(1, int(config.SNOWFLAKE_LOGIN_TIMEOUT_SECONDS))
    kwargs["query_timeout"] = max(1, int(config.SNOWFLAKE_NETWORK_TIMEOUT_SECONDS))
    kwargs["request_timeout"] = max(1, int(config.SNOWFLAKE_NETWORK_TIMEOUT_SECONDS))
    kwargs["connect_timeout"] = max(1, int(config.SNOWFLAKE_SOCKET_TIMEOUT_SECONDS))
    # Connector 5 enables token caching by default; keep credentials request-scoped.
    kwargs["client_store_temporary_credential"] = False
    kwargs["enable_server_session_keep_alive_auto_detection"] = True
    kwargs["session_parameters"] = {
        "STATEMENT_TIMEOUT_IN_SECONDS": max(1, int(config.SNOWFLAKE_STATEMENT_TIMEOUT_SECONDS)),
        "QUERY_TAG": _query_tag.get(),
    }
    return kwargs


@contextmanager
def connection(use_warehouse=True, include_context=True, force_service=False):
    mode = connection_mode()
    activity_id = activity_journal.start("DATABASE", "CONNECT", f"Open Snowflake connection ({mode})", details={"queryTag": _query_tag.get(), "mode": mode})
    try:
        raw_conn = snowflake.connector.connect(**_connection_kwargs(include_context=include_context, include_warehouse=use_warehouse, force_service=force_service))
        conn = _TrackedConnection(raw_conn)
        activity_journal.finish(activity_id)
    except Exception as exc:
        activity_journal.finish(activity_id, status="FAILED", error=exc)
        raise
    try:
        # Some connector/session combinations do not activate the warehouse even when
        # warehouse=... is passed. Force it for data queries only, not for /api/session.
        wh = _quote_identifier_path(config.SNOWFLAKE_WAREHOUSE) if use_warehouse else None
        if wh:
            cur = conn.cursor()
            try:
                cur.execute(f"USE WAREHOUSE {wh}")
            finally:
                cur.close()
        yield conn
    finally:
        conn.close()


@contextmanager
def connection_scope(use_warehouse=True, include_context=True, force_service=False):
    """Reuse one Snowflake connection across several related repository calls."""
    key = (bool(use_warehouse), bool(include_context), bool(force_service))
    existing = _scoped_connection.get()
    existing_key = _scoped_connection_key.get()
    if existing is not None and existing_key == key:
        yield existing
        return

    with connection(use_warehouse=use_warehouse, include_context=include_context, force_service=force_service) as conn:
        conn_token = _scoped_connection.set(conn)
        key_token = _scoped_connection_key.set(key)
        try:
            yield conn
        finally:
            _scoped_connection.reset(conn_token)
            _scoped_connection_key.reset(key_token)


def _current_scoped_connection(use_warehouse=True, include_context=True, force_service=False):
    key = (bool(use_warehouse), bool(include_context), bool(force_service))
    if _scoped_connection_key.get() == key:
        return _scoped_connection.get()
    return None


def query(sql, params=None, use_warehouse=True, include_context=True, force_service=False):
    scoped = _current_scoped_connection(use_warehouse=use_warehouse, include_context=include_context, force_service=force_service)
    if scoped is not None:
        cur = scoped.cursor(DictCursor)
        try:
            cur.execute(sql, params or {})
            return cur.fetchall()
        finally:
            cur.close()

    with connection(use_warehouse=use_warehouse, include_context=include_context, force_service=force_service) as conn:
        cur = conn.cursor(DictCursor)
        try:
            cur.execute(sql, params or {})
            return cur.fetchall()
        finally:
            cur.close()


def execute(sql, params=None, use_warehouse=True, include_context=True, force_service=False):
    scoped = _current_scoped_connection(use_warehouse=use_warehouse, include_context=include_context, force_service=force_service)
    if scoped is not None:
        cur = scoped.cursor(DictCursor)
        try:
            cur.execute(sql, params or {})
            try:
                return cur.fetchall()
            except Exception:
                return []
        finally:
            cur.close()

    with connection(use_warehouse=use_warehouse, include_context=include_context, force_service=force_service) as conn:
        cur = conn.cursor(DictCursor)
        try:
            cur.execute(sql, params or {})
            try:
                return cur.fetchall()
            except Exception:
                return []
        finally:
            cur.close()


def query_one(sql, params=None, use_warehouse=True, include_context=True, force_service=False):
    rows = query(sql, params=params, use_warehouse=use_warehouse, include_context=include_context, force_service=force_service)
    return dict(rows[0]) if rows else {}


def query_service(sql, params=None, use_warehouse=True, include_context=True):
    """Run a query as the service context, even when caller-rights token is present.

    Use this for application-owned audit/session tables so every user does not
    need direct DML privileges on APP_USER_SESSIONS / APP_USER_INTERACTIONS.
    """
    return query(sql, params=params, use_warehouse=use_warehouse, include_context=include_context, force_service=True)


def query_one_service(sql, params=None, use_warehouse=True, include_context=True):
    """Return one row using the service context, even with a caller token."""
    return query_one(sql, params=params, use_warehouse=use_warehouse, include_context=include_context, force_service=True)


def submit_service_query(sql, params=None):
    """Return a native query receipt, without waiting for the statement to finish."""
    with connection(force_service=True) as conn:
        cur = conn.cursor()
        try:
            cur.execute('ALTER SESSION SET ABORT_DETACHED_QUERY = FALSE')
            cur.execute_async(sql, params or {})
            return cur.sfqid
        finally:
            cur.close()


def service_query_result(query_id):
    """Wait for a submitted query in a background worker, using service credentials."""
    with connection(force_service=True) as conn:
        cur = conn.cursor(DictCursor)
        try:
            cur.get_results_from_sfqid(query_id)
            rows = cur.fetchall()
            return dict(rows[0]) if rows else {}
        finally:
            cur.close()


def execute_service(sql, params=None, use_warehouse=True, include_context=True):
    """Execute DML as the service context, even when caller-rights token is present."""
    return execute(sql, params=params, use_warehouse=use_warehouse, include_context=include_context, force_service=True)


def ping():
    return query_one(
        """
        SELECT
          CURRENT_ACCOUNT() AS ACCOUNT_NAME,
          CURRENT_USER() AS USER_NAME,
          CURRENT_ROLE() AS ROLE_NAME,
          CURRENT_DATABASE() AS DATABASE_NAME,
          CURRENT_SCHEMA() AS SCHEMA_NAME,
          CURRENT_WAREHOUSE() AS WAREHOUSE_NAME
        """
    )


def _basic_session_context():
    # Do not select a warehouse here. The current-user query must work even if the
    # caller has no USAGE/CALLER USAGE on the configured warehouse yet.
    return query_one(
        """
        SELECT
          CURRENT_ACCOUNT() AS ACCOUNT_NAME,
          CURRENT_USER() AS USER_NAME,
          CURRENT_ROLE() AS ROLE_NAME,
          CURRENT_WAREHOUSE() AS WAREHOUSE_NAME,
          CURRENT_DATABASE() AS DATABASE_NAME,
          CURRENT_SCHEMA() AS SCHEMA_NAME
        """,
        use_warehouse=False,
        include_context=False,
    )


def _lookup_user_profile(user_name):
    """Best-effort profile lookup. Never make /api/session depend on this."""
    first_name = ""
    last_name = ""
    display_name = ""
    if not user_name:
        return first_name, last_name, display_name

    try:
        pattern = str(user_name).replace("'", "''")
        rows = query(f"SHOW USERS LIKE '{pattern}'", use_warehouse=False, include_context=False)
        if rows:
            row = {str(k).upper(): v for k, v in dict(rows[0]).items()}
            first_name = str(row.get("FIRST_NAME") or "").strip()
            last_name = str(row.get("LAST_NAME") or "").strip()
            display_name = str(row.get("DISPLAY_NAME") or "").strip()
    except Exception:
        # Many caller roles cannot SHOW USERS. That is fine; use CURRENT_USER instead.
        pass

    return first_name, last_name, display_name


def _derive_name_from_user(user_name):
    """Create a friendly display name when Snowflake profile metadata is not visible.

    Many caller roles can read CURRENT_USER() but cannot SHOW USERS. In that case
    a Snowflake username such as ANDREAS.LARSSON is still enough for a useful UI
    display name: Andreas Larsson.
    """
    raw = str(user_name or "").strip()
    if not raw or raw.upper() == "UNKNOWN":
        return "", "", ""

    cleaned = raw.split("@")[0]
    parts = [p for p in re.split(r"[._\-\s]+", cleaned) if p]
    pretty = [p[:1].upper() + p[1:].lower() for p in parts]

    if not pretty:
        return "", "", raw

    first_name = pretty[0]
    last_name = " ".join(pretty[1:]) if len(pretty) > 1 else ""
    display_name = " ".join(pretty)
    return first_name, last_name, display_name


def session_context():
    """Current browser user context for UI and audit logging.

    Uses a warehouse-free query so missing warehouse grants cannot mask the caller user.
    Profile lookup is best-effort; if SHOW USERS is unavailable, we derive a
    friendly name from CURRENT_USER().
    """
    ctx = _basic_session_context()
    user_name = str(ctx.get("USER_NAME") or ctx.get("user_name") or "").strip()
    role_name = str(ctx.get("ROLE_NAME") or ctx.get("role_name") or "").strip()

    if config.KUMO_LOOKUP_USER_PROFILE:
        profile_first, profile_last, snowflake_display_name = _lookup_user_profile(user_name)
    else:
        profile_first, profile_last, snowflake_display_name = "", "", ""
    derived_first, derived_last, derived_display = _derive_name_from_user(user_name)

    first_name = profile_first or derived_first
    last_name = profile_last or derived_last

    configured_name = os.getenv("KUMO_DISPLAY_NAME", "").strip()
    display_name = configured_name or snowflake_display_name
    if not display_name and (profile_first or profile_last):
        display_name = f"{profile_first} {profile_last}".strip()
    if not display_name:
        display_name = derived_display or os.getenv("KUMO_USER_NAME", "").strip() or user_name or "KUMO user"

    # If no active warehouse is selected in the basic session, show the configured one.
    warehouse_name = str(ctx.get("WAREHOUSE_NAME") or "").strip() or config.SNOWFLAKE_WAREHOUSE or "Not selected"

    return {
        "displayName": display_name,
        "firstName": first_name,
        "lastName": last_name,
        "userName": user_name or "UNKNOWN",
        "roleName": role_name or "Unknown role",
        "warehouseName": warehouse_name,
        "mode": connection_mode(),
        "callerRightsActive": connection_mode() == "spcs-caller-oauth",
        "callerTokenPresent": caller_token_present(),
        "raw": ctx,
    }
