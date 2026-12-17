import json
import hashlib
import logging
import os
import socket
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Event, Lock, RLock, Thread
from flask import Flask, Response, jsonify, request, send_from_directory, g, stream_with_context, has_request_context
from flask_cors import CORS
from werkzeug.exceptions import HTTPException
from dotenv import load_dotenv

load_dotenv()

import config
import snowflake_client as sf

from notification_admin import notification_admin_bp
from file_ingestion import file_ingestion_bp
from batch_control import batch_control_bp
from orchestration_engine import orchestration_engine_bp

from workflow_commands import DBT_PROJECT_TEMPLATE, DBT_TARGET_TEMPLATE, validate_definition
import kumo_repository as repo
import orchestration_configuration as orchestration
from monitor_cache import monitor_cache
from orchestration_cache import orchestration_cache
from mock_data import MOCK_HISTORY, MOCK_MONITOR
from realtime_events import realtime_broker
from activity_log import activity_journal
from task_engine.integration import PREFIX as TASK_PROTOTYPE_PREFIX, register as register_task_prototype

# Warehouse access follows actual user demand, never process startup or probes.
_environment_lock = Lock()
_environment_ready = bool(config.USE_MOCK or not sf.is_configured())
_environment_error = None
_environment_retry_at = 0.0


def _ensure_environment():
    global _environment_ready, _environment_error, _environment_retry_at
    if _environment_ready:
        return
    with _environment_lock:
        if _environment_ready:
            return
        if time.monotonic() < _environment_retry_at:
            raise RuntimeError(_environment_error or 'Environment configuration is unavailable')
        try:
            if not os.getenv("KUMO_ENVIRONMENT_TABLE", "").strip():
                raise ValueError("Set KUMO_ENVIRONMENT_TABLE to the full environment parameter table path")
            config.apply_environment(sf.query(
                f"SELECT PARAMETER_KEY, CASE WHEN IS_SECRET THEN NULL ELSE PARAMETER_VALUE END AS PARAMETER_VALUE, "
                f"VALUE_TYPE, ACTIVE_FL, IS_SECRET, GET(OBJECT_CONSTRUCT(*), 'PARAMETER_ROLE')::VARCHAR AS PARAMETER_ROLE FROM {config.PARAMETER_STORE} "
                "WHERE INSTANCE_NAME = 'DEFAULT' AND PARAMETER_GROUP = 'ENVIRONMENT'",
                force_service=True, include_context=False,
            ))
            config.apply_orchestration_settings(sf.query(
                f"SELECT PARAMETER_KEY, PARAMETER_VALUE, VALUE_TYPE, ACTIVE_FL FROM {config.PARAMETER_STORE} "
                "WHERE INSTANCE_NAME = 'DEFAULT' AND PARAMETER_GROUP = 'ORCHESTRATION'",
                force_service=True, include_context=False,
            ))
            # These modules cache identifiers/SQL at import. Rebind them once,
            # under the bootstrap lock, before any reader or data route starts.
            import batch_control, file_ingestion, notification_admin
            batch_control.configure_routes()
            file_ingestion.configure_routes()
            notification_admin.configure_routes()
            _environment_ready, _environment_error = True, None
        except Exception as exc:
            _environment_error = str(exc)
            _environment_retry_at = time.monotonic() + 30
            raise


_CACHE_ONLY_PATHS = frozenset((
    '/api/health', '/api/activity', '/api/session', '/api/dashboard',
    '/api/snowflake/ping', '/api/users/active', '/api/admin/activity-log',
    '/api/admin/activity-log/download', '/api/orchestration/monitor',
    '/api/settings/refresh',
))


app = Flask(__name__, static_folder="static", static_url_path="")

CORS(app)

app.register_blueprint(notification_admin_bp)
app.register_blueprint(file_ingestion_bp)
app.register_blueprint(batch_control_bp)
app.register_blueprint(orchestration_engine_bp)


logging.basicConfig(level=logging.INFO)

_RUNTIME_ID = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
_STARTED_AT = datetime.now(timezone.utc)
_STARTED_MONOTONIC = time.monotonic()
_active_users_lock = Lock()
_active_users = {}
_session_cache_lock = Lock()
_session_cache = {}
_client_actors_lock = Lock()
_client_actors = {}
_live_run_locks_lock = Lock()
_live_run_locks = {}
_shared_run_locks_lock = Lock()
_shared_run_locks = {}
_recent_run_events_lock = Lock()
_recent_run_events = {}
_run_event_sequences_lock = Lock()
_run_event_sequences = {}
_RECENT_RUN_EVENT_TTL_SECONDS = 180
_TERMINAL_RUN_STATUSES = {
    "SUCCESS", "SUCCEEDED", "COMPLETED", "OK",
    "FAILED", "FAILURE", "ERROR", "CANCELLED", "CANCELED", "SKIPPED",
}
_RUN_STATUS_RANK = {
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
_dashboard_cache_lock = Lock()
_dashboard_cache_wake = Event()
_dashboard_cache_thread = None
_dashboard_cache = {
    "ping": {"ok": False, "mode": sf.connection_mode(), "error": "Dashboard cache is starting"},
    "activeUsers": {"ok": True, "source": "starting", "users": [], "count": 0},
    "generatedAt": None,
    "durationMs": None,
    "refreshing": False,
    "error": None,
    "refreshCount": 0,
}
_dashboard_cache_enabled = False
_runtime_settings_lock = Lock()
_dashboard_refresh_seconds = max(5, int(config.KUMO_DASHBOARD_CACHE_SECONDS or 30))
_activity_lease_lock = Lock()
_activity_lease_last_seen = 0.0
_activity_lease_last_seen_at = None
_background_services_lock = RLock()


def _build_info():
    return {
        "buildSha": os.getenv("KUMO_BUILD_SHA", "").strip() or "local",
        "imageVersion": os.getenv("KUMO_IMAGE_VERSION", "").strip() or "latest",
        "containerId": socket.gethostname(),
        "startedAt": _STARTED_AT.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "uptimeSeconds": max(0, int(time.monotonic() - _STARTED_MONOTONIC)),
        "runtimeId": _RUNTIME_ID,
    }


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _json_size_bytes(value):
    try:
        return len(json.dumps(value, default=str, separators=(",", ":")).encode("utf-8"))
    except Exception:
        return 0


def _process_memory_snapshot():
    fields = {"VmRSS": "rssBytes", "VmHWM": "peakRssBytes", "VmSize": "virtualBytes"}
    result = {target: None for target in fields.values()}
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as status_file:
            for line in status_file:
                name, _, raw_value = line.partition(":")
                if name not in fields:
                    continue
                value_kb = int(raw_value.strip().split()[0])
                result[fields[name]] = value_kb * 1024
    except (OSError, ValueError, IndexError):
        pass
    return result


def _backend_cache_snapshot():
    monitor_payload = monitor_cache.get()
    dashboard_payload = _dashboard_cache_snapshot()
    return {
        "orchestration": orchestration_cache.diagnostics(),
        "monitor": {
            **monitor_cache.diagnostics(),
            "source": monitor_payload.get("source"),
            "workflowCount": len(monitor_payload.get("workflows") or []),
            "payloadBytes": _json_size_bytes(monitor_payload),
        },
        "dashboard": {
            **_dashboard_cache_diagnostics(),
            "payloadBytes": _json_size_bytes(dashboard_payload),
        },
    }


def _next_run_event_sequence(workflow_id):
    workflow_id = str(workflow_id or "")
    with _run_event_sequences_lock:
        current = int(_run_event_sequences.get(workflow_id) or 0) + 1
        _run_event_sequences[workflow_id] = current
        return current


def _remember_run_event(event):
    workflow_id = str((event or {}).get("workflowId") or "")
    if not workflow_id:
        return event
    if event.get("sequence") is None:
        event["sequence"] = _next_run_event_sequence(workflow_id)
    item = dict(event or {})
    item["rememberedAt"] = _now_iso()
    item["_rememberedMonotonic"] = time.monotonic()
    with _recent_run_events_lock:
        _recent_run_events[workflow_id] = item
        _prune_recent_run_events_locked()
    return item


def _publish_run_event(event_type, event):
    prepared = _remember_run_event(event)
    realtime_broker.publish(event_type, prepared)
    return prepared


def _prune_recent_run_events_locked():
    now = time.monotonic()
    for workflow_id, event in list(_recent_run_events.items()):
        if now - float(event.get("_rememberedMonotonic") or now) > _RECENT_RUN_EVENT_TTL_SECONDS:
            _recent_run_events.pop(workflow_id, None)


def _recent_run_event_list():
    with _recent_run_events_lock:
        _prune_recent_run_events_locked()
        return [
            {k: v for k, v in event.items() if not str(k).startswith("_")}
            for event in _recent_run_events.values()
        ]


def _upsert_live_run_lock(lock):
    if not lock or not lock.get("workflowId"):
        return None
    item = dict(lock)
    item["updatedAt"] = _now_iso()
    item["_updatedMonotonic"] = time.monotonic()
    with _live_run_locks_lock:
        previous = _live_run_locks.get(str(item["workflowId"]), {})
        previous_status = str(previous.get("status") or "").upper()
        next_status = str(item.get("status") or "").upper()
        previous_run = str(previous.get("runId") or "")
        next_run = str(item.get("runId") or previous_run or "")
        # A workflow's local lock slot is reused for each run. Never let actor,
        # timing, or status fields from the preceding run leak into a new one.
        if previous_run and next_run and previous_run != next_run:
            previous = {}
            previous_status = ""
        if (
            previous_status
            and next_status
            and previous_run == next_run
            and _RUN_STATUS_RANK.get(previous_status, 0) > _RUN_STATUS_RANK.get(next_status, 0)
        ):
            item["status"] = previous_status
        _live_run_locks[str(item["workflowId"])] = {**previous, **item}
        return dict(_live_run_locks[str(item["workflowId"])])


def _active_local_run_lock(workflow_id):
    workflow_id = str(workflow_id or "")
    if not workflow_id:
        return None
    with _live_run_locks_lock:
        lock = dict(_live_run_locks.get(workflow_id) or {})
    if not lock:
        return None
    status = str(lock.get("status") or "").upper()
    if status in _TERMINAL_RUN_STATUSES:
        return None
    updated = float(lock.get("_updatedMonotonic") or time.monotonic())
    ttl_seconds = max(60, int(getattr(config, "KUMO_RUN_LOCK_TTL_MINUTES", 360)) * 60)
    if time.monotonic() - updated > ttl_seconds:
        _release_live_run_lock(workflow_id)
        return None
    return {k: v for k, v in lock.items() if not str(k).startswith("_")}


def _persist_live_run_lock_async(lock, actor=None):
    if config.USE_MOCK or not sf.is_configured() or not lock:
        return
    client_ip = _client_ip() if has_request_context() else ""
    user_agent = _user_agent() if has_request_context() else ""

    def worker():
        try:
            _persist_live_run_lock(lock, actor=actor, client_ip=client_ip, user_agent=user_agent)
        except Exception as exc:
            app.logger.warning("Could not persist shared run lock: %s", exc)

    Thread(target=worker, name="kumo-lock-persist", daemon=True).start()


def _persist_live_run_lock(lock, actor=None, client_ip="", user_agent=""):
    if config.USE_MOCK or not sf.is_configured() or not lock:
        return
    repo.upsert_workflow_run_lock(lock, actor=actor, client_ip=client_ip, user_agent=user_agent)


def _release_live_run_lock(workflow_id):
    if not workflow_id:
        return
    with _live_run_locks_lock:
        _live_run_locks.pop(str(workflow_id), None)
    with _shared_run_locks_lock:
        _shared_run_locks.pop(str(workflow_id), None)


def _reconcile_live_run_locks(payload):
    terminal = {
        "SUCCESS", "SUCCEEDED", "COMPLETED", "OK",
        "FAILED", "FAILURE", "ERROR", "CANCELLED", "CANCELED", "SKIPPED",
    }
    workflows = payload.get("workflows") if isinstance(payload, dict) else []
    by_id = {str(w.get("workflowId")): w for w in workflows or []}
    with _live_run_locks_lock:
        for workflow_id, lock in list(_live_run_locks.items()):
            workflow = by_id.get(str(workflow_id))
            if not workflow:
                continue
            same_run = lock.get("runId") and str(workflow.get("lastRunId") or "") == str(lock.get("runId"))
            status = str(workflow.get("lastStatus") or "").upper()
            if same_run and status in terminal:
                _live_run_locks.pop(workflow_id, None)


def _live_run_lock_list():
    ttl_seconds = max(60, int(getattr(config, "KUMO_RUN_LOCK_TTL_MINUTES", 360)) * 60)
    now = time.monotonic()
    with _live_run_locks_lock:
        for workflow_id, lock in list(_live_run_locks.items()):
            if now - float(lock.get("_updatedMonotonic") or now) > ttl_seconds:
                _live_run_locks.pop(workflow_id, None)
        memory_locks = [
            {k: v for k, v in lock.items() if not str(k).startswith("_")}
            for lock in _live_run_locks.values()
        ]
    with _shared_run_locks_lock:
        shared_locks = list(_shared_run_locks.values())
    merged = {str(lock.get("workflowId")): lock for lock in shared_locks if lock.get("workflowId")}
    for lock in memory_locks:
        if lock.get("workflowId"):
            merged[str(lock.get("workflowId"))] = {**merged.get(str(lock.get("workflowId")), {}), **lock}
    return list(merged.values())


def _refresh_shared_run_locks_once():
    if config.USE_MOCK or not sf.is_configured():
        return
    try:
        locks = repo.load_active_run_locks()
    except Exception as exc:
        app.logger.warning("Could not refresh shared run locks: %s", exc)
        return
    with _shared_run_locks_lock:
        _shared_run_locks.clear()
        for lock in locks:
            if lock.get("workflowId"):
                _shared_run_locks[str(lock.get("workflowId"))] = lock


def _start_shared_lock_sync():
    def worker():
        interval = max(2, int(getattr(config, "KUMO_SHARED_LOCK_SYNC_SECONDS", 5) or 5))
        while True:
            _refresh_shared_run_locks_once()
            time.sleep(interval)

    Thread(target=worker, name="kumo-shared-lock-sync", daemon=True).start()


class StatusCoordinator:
    def __init__(self):
        self._lock = RLock()
        self._wake = Event()
        self._thread = None
        self._client_count = 0
        self._active_runs = {}
        self._last_monitor_poll = 0.0
        self._last_lock_poll = 0.0
        self._shared_lock_signatures = {}

    def set_client_count(self, count):
        with self._lock:
            self._client_count = max(0, int(count or 0))
            self._ensure_thread_locked()
        self._wake.set()

    def track_run(self, workflow_id, workflow_name, run_id, actor=None, requested_by=None):
        if not workflow_id or not run_id:
            return
        key = (str(workflow_id), str(run_id))
        with self._lock:
            previous = self._active_runs.get(key) or {}
            self._active_runs[key] = {
                **previous,
                "workflowId": str(workflow_id),
                "workflowName": workflow_name or str(workflow_id),
                "runId": str(run_id),
                "actor": actor or previous.get("actor") or {},
                "requestedBy": requested_by or previous.get("requestedBy") or "",
                "lastStatus": previous.get("lastStatus"),
                "trackedAt": previous.get("trackedAt") or time.monotonic(),
                "deadline": max(float(previous.get("deadline") or 0), time.monotonic() + 30 * 60),
            }
            self._ensure_thread_locked()
        self._wake.set()

    def _ensure_thread_locked(self):
        if config.LEGACY_ENGINE_RETIRED:
            return
        if self._thread and self._thread.is_alive():
            return
        if self._client_count <= 0:
            return
        self._thread = Thread(target=self._loop, name="kumo-status-coordinator", daemon=True)
        self._thread.start()

    def _snapshot(self):
        with self._lock:
            return self._client_count, list(self._active_runs.values())

    def diagnostics(self):
        with self._lock:
            return {
                "clientCount": self._client_count,
                "activeRuns": [
                    {
                        "workflowId": run.get("workflowId"),
                        "workflowName": run.get("workflowName"),
                        "runId": run.get("runId"),
                        "lastStatus": run.get("lastStatus"),
                    }
                    for run in self._active_runs.values()
                ],
                "threadAlive": bool(self._thread and self._thread.is_alive()),
            }

    def _remove_run(self, workflow_id, run_id):
        with self._lock:
            self._active_runs.pop((str(workflow_id), str(run_id)), None)

    def _update_run_status(self, run, status_row):
        workflow_id = run["workflowId"]
        workflow_name = run["workflowName"]
        run_id = run["runId"]
        actor = run.get("actor") or {}
        requested_by = run.get("requestedBy") or status_row.get("lastRequestedBy") or ""
        status = str(status_row.get("status") or "").upper()
        if not status:
            return False

        with _live_run_locks_lock:
            current_status = str((_live_run_locks.get(str(workflow_id)) or {}).get("status") or "").upper()
        if _RUN_STATUS_RANK.get(current_status, 0) > _RUN_STATUS_RANK.get(status, 0):
            return False

        if status == run.get("lastStatus"):
            return status in _TERMINAL_RUN_STATUSES

        run["lastStatus"] = status
        app.logger.info(
            "KUMO_RUN_TIMING workflow_id=%s step=status_observed run_id=%s status=%s elapsed_ms=%d",
            workflow_id,
            run_id,
            status,
            int((time.monotonic() - float(run.get("trackedAt") or time.monotonic())) * 1000),
        )
        current_lock = _upsert_live_run_lock({
            "workflowId": workflow_id,
            "workflowName": workflow_name,
            "runId": run_id,
            "status": status,
            "requestedBy": requested_by,
            "requestedAt": status_row.get("lastRequestedAt"),
            "lastStartTime": status_row.get("lastStartTime"),
            "lastEndTime": status_row.get("lastEndTime"),
            "message": f"Run is {status}.",
        })
        _persist_live_run_lock_async(current_lock, actor=actor)
        event = {
            "workflowId": workflow_id,
            "workflowName": workflow_name,
            "runId": run_id,
            "status": status,
            "lock": current_lock,
            "actor": actor,
            "requestedBy": requested_by,
            **status_row,
        }
        _publish_run_event("workflow_run_status", event)

        if status in _TERMINAL_RUN_STATUSES:
            _release_live_run_lock(workflow_id)
            try:
                repo.release_workflow_run_lock_for_run(workflow_id, run_id=run_id, status=status, reason="HISTORY_TERMINAL")
            except Exception as exc:
                app.logger.warning("Could not release shared run lock: %s", exc)
            terminal_event = {
                "workflowId": workflow_id,
                "workflowName": workflow_name,
                "runId": run_id,
                "status": status,
                "lock": None,
                "actor": actor,
                "requestedBy": requested_by,
                **status_row,
            }
            _publish_run_event("workflow_run_status", terminal_event)
            return True
        return False

    def _poll_active_runs(self, active_runs):
        now = time.monotonic()
        for run in active_runs:
            if now > float(run.get("deadline") or 0):
                self._remove_run(run["workflowId"], run["runId"])
                continue
            try:
                with sf.query_tag("KUMO_MONITOR_RUN_STATUS"):
                    status_row = repo.get_workflow_run_status(run["workflowId"], run["runId"])
            except Exception as exc:
                app.logger.warning("Could not poll workflow run status: %s", exc)
                continue
            if not status_row:
                continue
            if self._update_run_status(run, status_row):
                self._remove_run(run["workflowId"], run["runId"])

    def _sync_shared_locks(self):
        with sf.query_tag("KUMO_MONITOR_RUN_LOCK_POLL"):
            locks = repo.load_active_run_locks()
        with _shared_run_locks_lock:
            _shared_run_locks.clear()
            for lock in locks:
                if lock.get("workflowId"):
                    _shared_run_locks[str(lock.get("workflowId"))] = lock

        seen = set()
        for lock in locks:
            workflow_id = str(lock.get("workflowId") or "")
            if not workflow_id:
                continue
            seen.add(workflow_id)
            run_id = str(lock.get("runId") or "")
            status = str(lock.get("status") or "QUEUED").upper()
            signature = (run_id, status)
            if self._shared_lock_signatures.get(workflow_id) != signature:
                self._shared_lock_signatures[workflow_id] = signature
                current_lock = _upsert_live_run_lock(lock)
                if status == "INITIATING":
                    event_type = "workflow_run_requested"
                elif status == "QUEUED":
                    event_type = "workflow_run_queued"
                else:
                    event_type = "workflow_run_status"
                event = {
                    "workflowId": workflow_id,
                    "workflowName": lock.get("workflowName") or workflow_id,
                    "runId": run_id,
                    "status": status,
                    "lock": current_lock,
                    "requestedBy": lock.get("requestedBy") or "",
                }
                _publish_run_event(event_type, event)
            if run_id and status not in _TERMINAL_RUN_STATUSES:
                self.track_run(
                    workflow_id,
                    lock.get("workflowName") or workflow_id,
                    run_id,
                    actor={},
                    requested_by=lock.get("requestedBy") or "",
                )

        for workflow_id in list(self._shared_lock_signatures):
            if workflow_id not in seen:
                self._shared_lock_signatures.pop(workflow_id, None)

    def _poll_monitor_if_due(self, client_count, active_count):
        if config.USE_MOCK or not sf.is_configured():
            return
        now = time.monotonic()
        slow_interval = max(5.0, float(getattr(config, "KUMO_STATUS_IDLE_POLL_SECONDS", 30) or 30))
        interval = slow_interval
        if client_count <= 0:
            return
        if now - self._last_monitor_poll < interval:
            return
        self._last_monitor_poll = now
        payload = monitor_cache.get()
        _reconcile_live_run_locks(payload)

    def _poll_shared_locks_if_due(self, client_count, active_count):
        if config.USE_MOCK or not sf.is_configured():
            return
        now = time.monotonic()
        active_interval = max(0.5, float(getattr(config, "KUMO_STATUS_ACTIVE_POLL_SECONDS", 1) or 1))
        idle_interval = max(2.0, float(getattr(config, "KUMO_SHARED_LOCK_SYNC_SECONDS", 5) or 5))
        interval = active_interval if active_count > 0 else idle_interval
        if client_count <= 0:
            return
        if now - self._last_lock_poll < interval:
            return
        self._last_lock_poll = now
        self._sync_shared_locks()

    def _loop(self):
        idle_since = None
        active_interval = max(0.5, float(getattr(config, "KUMO_STATUS_ACTIVE_POLL_SECONDS", 1) or 1))
        idle_grace = max(1.0, float(getattr(config, "KUMO_STATUS_COORDINATOR_IDLE_GRACE_SECONDS", 10) or 10))
        while True:
            client_count, active_runs = self._snapshot()
            active_count = len(active_runs)
            if client_count <= 0:
                if idle_since is None:
                    idle_since = time.monotonic()
                if time.monotonic() - idle_since >= idle_grace:
                    with self._lock:
                        if self._client_count <= 0:
                            self._thread = None
                            return
                self._wake.wait(timeout=idle_grace)
                self._wake.clear()
                continue

            idle_since = None
            if active_runs:
                self._poll_active_runs(active_runs)
            self._poll_shared_locks_if_due(client_count, active_count)
            self._poll_monitor_if_due(client_count, active_count)
            self._wake.wait(timeout=active_interval if (active_runs or client_count > 0) else 5.0)
            self._wake.clear()


status_coordinator = StatusCoordinator()


def _set_realtime_client_count(count):
    count = max(0, int(count or 0))
    _ensure_background_services()
    try:
        realtime_broker.publish("realtime_state", _realtime_runtime_state())
    except Exception as exc:
        app.logger.debug("Could not publish realtime state: %s", exc)


realtime_broker.set_client_count_callback(_set_realtime_client_count)


def _activity_lease_diagnostics():
    with _activity_lease_lock:
        last_seen = float(_activity_lease_last_seen or 0)
        last_seen_at = _activity_lease_last_seen_at
    lease_seconds = max(30, int(config.KUMO_ACTIVITY_LEASE_SECONDS or 90))
    age = time.monotonic() - last_seen if last_seen else None
    return {
        "active": bool(last_seen and age < lease_seconds),
        "leaseSeconds": lease_seconds,
        "ageSeconds": round(age, 1) if age is not None else None,
        "remainingSeconds": round(max(0.0, lease_seconds - age), 1) if age is not None else 0,
        "lastActivityAt": last_seen_at,
    }


def _user_key(session_info):
    user_name = str(session_info.get("userName") or "").strip()
    if user_name.upper() in ("UNKNOWN", "UNIDENTIFIED"):
        return "UNKNOWN"
    if user_name:
        return user_name.upper()
    display_name = str(session_info.get("displayName") or "").strip()
    return display_name.upper() if display_name else "UNKNOWN"


def _session_cache_key():
    token = request.headers.get("Sf-Context-Current-User-Token", "").strip() if has_request_context() else ""
    if token:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()
    return f"mode:{sf.connection_mode()}"


def _request_client_id():
    if not has_request_context():
        return ""
    return str(request.headers.get("X-Kumo-Client-Id") or request.args.get("clientId") or "").strip()[:100]


def _identified_session(value):
    user = str((value or {}).get("userName") or "").strip()
    return bool(user and user.upper() not in ("UNKNOWN", "UNIDENTIFIED") and value.get("ok") is not False and not value.get("systemActor"))


def _register_client_actor(session_info):
    client_id = _request_client_id()
    if not client_id or not _identified_session(session_info):
        return
    actor = {key: session_info[key] for key in (
        'userName', 'displayName', 'firstName', 'lastName', 'roleName', 'warehouseName',
        'mode', 'callerRightsActive', 'callerTokenPresent') if key in session_info}
    now = time.monotonic()
    with _client_actors_lock:
        token_key = _session_cache_key()
        if sf.connection_mode() == 'spcs-service-oauth':
            previous = _client_actors.get(client_id, {})
            if previous.get('actor', {}).get('userName') != actor.get('userName'):
                return
            token_key = previous.get('tokenKey')
        _client_actors[client_id] = {"actor": actor, "tokenKey": token_key, "lastSeenMonotonic": now}
        stale = [key for key, value in _client_actors.items() if now - float(value.get("lastSeenMonotonic") or 0) > 600]
        for key in stale:
            _client_actors.pop(key, None)


def _client_actor():
    client_id = _request_client_id()
    if not client_id:
        return None
    now = time.monotonic()
    with _client_actors_lock:
        item = _client_actors.get(client_id)
        if not item or now - float(item.get("lastSeenMonotonic") or 0) > 600:
            _client_actors.pop(client_id, None)
            return None
        # A caller token takes precedence over a reused/duplicated browser ID.
        if request.headers.get('Sf-Context-Current-User-Token') and item.get('tokenKey') != _session_cache_key():
            return None
        item["lastSeenMonotonic"] = now
        return dict(item.get("actor") or {})


def _cached_session_context():
    if sf.connection_mode() == 'spcs-service-oauth':
        actor = _client_actor()
        if actor:
            return {**actor, 'callerTokenPresent': False, 'callerRightsActive': False}
        # CURRENT_USER() without a caller token would identify the service owner.
        raise PermissionError('Snowflake user identity is not available yet. Retrying the session lookup.')
    key = _session_cache_key()
    ttl = max(10, int(config.KUMO_SESSION_CACHE_SECONDS or 300))
    with _session_cache_lock:
        cached = _session_cache.setdefault(key, {})
        lookup_lock = cached.setdefault('lookupLock', Lock())
    # Concurrent requests for one caller share a lookup; other callers do not wait.
    with lookup_lock:
        now = time.monotonic()
        with _session_cache_lock:
            cached = _session_cache.setdefault(key, cached)
            if _identified_session(cached.get('session')) and now - float(cached.get('cachedMonotonic') or 0) < ttl:
                return dict(cached['session'])
            if now < cached.get('retryAt', 0):
                raise RuntimeError('Snowflake user identity is temporarily unavailable. Retrying shortly.')
        try:
            with sf.query_tag("KUMO_MONITOR_USER_SESSION"):
                session_info = sf.session_context()
            if not _identified_session(session_info):
                raise RuntimeError('Snowflake did not return an identified user. Retrying the session lookup.')
        except Exception:
            with _session_cache_lock:
                cached['retryAt'] = time.monotonic() + 2
            raise
        with _session_cache_lock:
            cached.update(session=dict(session_info), cachedMonotonic=time.monotonic(), retryAt=0)
            if len(_session_cache) > 200:
                oldest = sorted((item for item, value in _session_cache.items() if not value.get('lookupLock') or not value['lookupLock'].locked()),
                                key=lambda item: _session_cache[item].get('cachedMonotonic', 0))[:50]
                for stale_key in oldest:
                    _session_cache.pop(stale_key, None)
        return session_info


def _register_active_user(session_info, source="session"):
    key = _user_key(session_info)
    if not key or key == "UNKNOWN":
        return None

    now = _now_iso()
    item = {
        "userName": session_info.get("userName") or key,
        "displayName": session_info.get("displayName") or session_info.get("userName") or key,
        "firstName": session_info.get("firstName") or "",
        "lastName": session_info.get("lastName") or "",
        "roleName": session_info.get("roleName") or "Unknown role",
        "warehouseName": session_info.get("warehouseName") or "Not selected",
        "mode": session_info.get("mode") or "unknown",
        "callerRightsActive": bool(session_info.get("callerRightsActive")),
        "callerTokenPresent": bool(session_info.get("callerTokenPresent")),
        "source": source,
    }

    with _active_users_lock:
        previous = _active_users.get(key, {})
        item["firstSeenAt"] = previous.get("firstSeenAt") or now
        item["lastSeenAt"] = now
        item["hitCount"] = int(previous.get("hitCount") or 0) + 1
        _active_users[key] = item

    return item


def _active_user_list():
    with _active_users_lock:
        rows = list(_active_users.values())
    rows.sort(key=lambda r: r.get("lastSeenAt") or "", reverse=True)
    return rows


def _merge_active_users(persistent_users):
    merged = {}
    for user in persistent_users or []:
        key = _user_key(user)
        if key and key != "UNKNOWN":
            merged[key] = dict(user)
    for user in _active_user_list():
        key = _user_key(user)
        if key and key != "UNKNOWN":
            merged[key] = {**merged.get(key, {}), **user}
    rows = list(merged.values())
    rows.sort(key=lambda r: r.get("lastSeenAt") or r.get("lastInteractionAt") or "", reverse=True)
    return rows


def _live_active_users():
    """Return one presence row per user with a currently open SSE connection."""
    users = {}
    for client in realtime_broker.client_details():
        key = _user_key(client)
        # An SSE connection can briefly arrive before SPCS has resolved its
        # caller token. It is a connection, but not an identified logged-in
        # user and must not be rendered as a separate person.
        if not key or key in ("UNKNOWN", "UNIDENTIFIED"):
            continue
        connected_at = client.get("connectedAt")
        last_activity_at = client.get("lastActivityAt") or connected_at
        existing = users.get(key)
        if existing:
            existing["connectionCount"] = int(existing.get("connectionCount") or 1) + 1
            if last_activity_at and last_activity_at > (existing.get("lastSeenAt") or ""):
                existing["lastSeenAt"] = last_activity_at
            if connected_at and connected_at < (existing.get("firstSeenAt") or connected_at):
                existing["firstSeenAt"] = connected_at
            continue
        users[key] = {
            "userName": client.get("userName") or key,
            "displayName": client.get("displayName") or client.get("userName") or key,
            "roleName": client.get("roleName") or "Unknown role",
            "firstSeenAt": connected_at,
            "lastSeenAt": last_activity_at,
            "source": "live-connection",
            "connectionCount": 1,
        }
    rows = list(users.values())
    rows.sort(key=lambda row: row.get("lastSeenAt") or "", reverse=True)
    return rows


def _client_ip():
    forwarded = request.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.headers.get("X-Real-IP") or request.remote_addr or ""


def _user_agent():
    return request.headers.get("User-Agent", "")[:1000]


def _json_dumps(value):
    try:
        return json.dumps(value if value is not None else {}, default=str)
    except Exception:
        return json.dumps({"serializationError": str(value)[:1000]})


def _audit_enabled():
    return bool(getattr(config, "KUMO_AUDIT_ENABLED", True)) and sf.is_configured() and not config.USE_MOCK


def _persist_user_session(session_info, source="session", last_action=None):
    """Persist latest seen user data to KUMO APP_USER_SESSIONS.

    This uses the service context, not the caller context, so normal users do not
    need direct DML privileges on the application audit tables.
    """
    _register_active_user(session_info, source=source)
    if not _audit_enabled():
        return

    user_name = str(session_info.get("userName") or "").strip() or "UNKNOWN"
    if user_name.upper() == "UNKNOWN":
        return

    params = {
        "user_name": user_name,
        "display_name": session_info.get("displayName") or user_name,
        "first_name": session_info.get("firstName") or "",
        "last_name": session_info.get("lastName") or "",
        "role_name": session_info.get("roleName") or "Unknown role",
        "warehouse_name": session_info.get("warehouseName") or "Not selected",
        "session_mode": session_info.get("mode") or sf.connection_mode(),
        "caller_rights_active": bool(session_info.get("callerRightsActive")),
        "caller_token_present": bool(session_info.get("callerTokenPresent")),
        "last_action": last_action or source,
        "client_ip": _client_ip(),
        "user_agent": _user_agent(),
        "extra_json": _json_dumps({"source": source, "raw": session_info.get("raw") or {}}),
    }

    sql = f"""
    MERGE INTO {config.T_APP_USER_SESSIONS} t
    USING (
      SELECT
        %(user_name)s AS USER_NAME,
        %(display_name)s AS DISPLAY_NAME,
        %(first_name)s AS FIRST_NAME,
        %(last_name)s AS LAST_NAME,
        %(role_name)s AS ROLE_NAME,
        %(warehouse_name)s AS WAREHOUSE_NAME,
        %(session_mode)s AS SESSION_MODE,
        %(caller_rights_active)s AS CALLER_RIGHTS_ACTIVE,
        %(caller_token_present)s AS CALLER_TOKEN_PRESENT,
        %(last_action)s AS LAST_ACTION,
        %(client_ip)s AS CLIENT_IP,
        %(user_agent)s AS USER_AGENT,
        PARSE_JSON(%(extra_json)s) AS EXTRA
    ) s
    ON t.USER_NAME = s.USER_NAME
    WHEN MATCHED THEN UPDATE SET
      DISPLAY_NAME = s.DISPLAY_NAME,
      FIRST_NAME = s.FIRST_NAME,
      LAST_NAME = s.LAST_NAME,
      ROLE_NAME = s.ROLE_NAME,
      WAREHOUSE_NAME = s.WAREHOUSE_NAME,
      SESSION_MODE = s.SESSION_MODE,
      CALLER_RIGHTS_ACTIVE = s.CALLER_RIGHTS_ACTIVE,
      CALLER_TOKEN_PRESENT = s.CALLER_TOKEN_PRESENT,
      LAST_SEEN_AT = CURRENT_TIMESTAMP(),
      LAST_INTERACTION_AT = IFF(s.LAST_ACTION IS NULL, t.LAST_INTERACTION_AT, CURRENT_TIMESTAMP()),
      LAST_ACTION = COALESCE(s.LAST_ACTION, t.LAST_ACTION),
      HIT_COUNT = COALESCE(t.HIT_COUNT, 0) + 1,
      CLIENT_IP = s.CLIENT_IP,
      USER_AGENT = s.USER_AGENT,
      EXTRA = s.EXTRA,
      UPDATED_AT = CURRENT_TIMESTAMP()
    WHEN NOT MATCHED THEN INSERT (
      USER_NAME, DISPLAY_NAME, FIRST_NAME, LAST_NAME, ROLE_NAME, WAREHOUSE_NAME,
      SESSION_MODE, CALLER_RIGHTS_ACTIVE, CALLER_TOKEN_PRESENT,
      FIRST_SEEN_AT, LAST_SEEN_AT, LAST_INTERACTION_AT, LAST_ACTION, HIT_COUNT,
      CLIENT_IP, USER_AGENT, EXTRA, UPDATED_AT
    ) VALUES (
      s.USER_NAME, s.DISPLAY_NAME, s.FIRST_NAME, s.LAST_NAME, s.ROLE_NAME, s.WAREHOUSE_NAME,
      s.SESSION_MODE, s.CALLER_RIGHTS_ACTIVE, s.CALLER_TOKEN_PRESENT,
      CURRENT_TIMESTAMP(), CURRENT_TIMESTAMP(), CURRENT_TIMESTAMP(), s.LAST_ACTION, 1,
      s.CLIENT_IP, s.USER_AGENT, s.EXTRA, CURRENT_TIMESTAMP()
    )
    """
    try:
        sf.execute_service(sql, params=params, use_warehouse=True, include_context=True)
    except Exception as exc:
        app.logger.warning("Could not persist app user session: %s", exc)


def _load_persistent_users(limit=50):
    if not _audit_enabled():
        return _active_user_list()
    try:
        rows = sf.query_service(
            f"""
            SELECT
              USER_NAME,
              DISPLAY_NAME,
              FIRST_NAME,
              LAST_NAME,
              ROLE_NAME,
              WAREHOUSE_NAME,
              SESSION_MODE,
              CALLER_RIGHTS_ACTIVE,
              CALLER_TOKEN_PRESENT,
              FIRST_SEEN_AT,
              LAST_SEEN_AT,
              LAST_INTERACTION_AT,
              LAST_ACTION,
              HIT_COUNT,
              CLIENT_IP
            FROM {config.T_APP_USER_SESSIONS}
            ORDER BY LAST_SEEN_AT DESC NULLS LAST
            LIMIT {int(limit)}
            """,
            use_warehouse=True,
            include_context=True,
        )
        out = []
        for row in rows:
            r = {str(k).upper(): v for k, v in dict(row).items()}
            out.append({
                "userName": r.get("USER_NAME"),
                "displayName": r.get("DISPLAY_NAME") or r.get("USER_NAME"),
                "firstName": r.get("FIRST_NAME") or "",
                "lastName": r.get("LAST_NAME") or "",
                "roleName": r.get("ROLE_NAME") or "Unknown role",
                "warehouseName": r.get("WAREHOUSE_NAME") or "Not selected",
                "mode": r.get("SESSION_MODE") or "unknown",
                "callerRightsActive": bool(r.get("CALLER_RIGHTS_ACTIVE")),
                "callerTokenPresent": bool(r.get("CALLER_TOKEN_PRESENT")),
                "firstSeenAt": r.get("FIRST_SEEN_AT"),
                "lastSeenAt": r.get("LAST_SEEN_AT"),
                "lastInteractionAt": r.get("LAST_INTERACTION_AT"),
                "lastAction": r.get("LAST_ACTION") or "",
                "hitCount": int(r.get("HIT_COUNT") or 0),
                "clientIp": r.get("CLIENT_IP") or "",
            })
        return _merge_active_users(out)
    except Exception as exc:
        app.logger.warning("Could not load persistent app users: %s", exc)
        return _active_user_list()


def _dashboard_session_snapshot():
    if config.USE_MOCK or not sf.is_configured():
        return {
            "ok": True,
            "displayName": "Andreas Larsson",
            "firstName": "Andreas",
            "lastName": "Larsson",
            "userName": "ANDREAS",
            "roleName": "KUMO_ADMIN_ROLE",
            "warehouseName": config.SNOWFLAKE_WAREHOUSE or config.DEFAULT_TASK_WAREHOUSE,
            "mode": "mock",
            "callerRightsActive": False,
            "callerTokenPresent": False,
        }

    if sf.connection_mode() == "password":
        display_name = os.getenv("KUMO_DISPLAY_NAME", "").strip() or config.SNOWFLAKE_USER or "KUMO user"
        parts = display_name.split()
        return {
            "ok": True,
            "displayName": display_name,
            "firstName": parts[0] if parts else "",
            "lastName": parts[-1] if len(parts) > 1 else "",
            "userName": config.SNOWFLAKE_USER or "UNKNOWN",
            "roleName": config.SNOWFLAKE_ROLE or "Unknown role",
            "warehouseName": config.SNOWFLAKE_WAREHOUSE or "Not selected",
            "mode": "password",
            "callerRightsActive": False,
            "callerTokenPresent": False,
        }

    try:
        session_info = _cached_session_context()
        _register_active_user(session_info, source="dashboard")
        return {"ok": True, **session_info}
    except Exception as exc:
        app.logger.warning("Could not resolve dashboard session context: %s", exc)

    return {
        "ok": True,
        "displayName": "KUMO user",
        "firstName": "",
        "lastName": "",
        "userName": "UNKNOWN",
        "roleName": "Unknown role",
        "warehouseName": config.SNOWFLAKE_WAREHOUSE or "Not selected",
        "mode": sf.connection_mode(),
        "callerRightsActive": sf.connection_mode() == "spcs-caller-oauth",
        "callerTokenPresent": sf.caller_token_present(),
    }


def _dashboard_ping_snapshot():
    monitor_payload = monitor_cache.get()
    source = monitor_payload.get("source") if isinstance(monitor_payload, dict) else None
    error = monitor_payload.get("error") if isinstance(monitor_payload, dict) else None
    if config.USE_MOCK:
        return {
            "ok": False,
            "mode": sf.connection_mode(),
            "error": "Mock mode is enabled",
        }
    return {
        "ok": source == "snowflake" and not error,
        "mode": sf.connection_mode(),
        "error": error,
        "source": "monitor-cache",
    }


def _refresh_dashboard_cache_once():
    global _dashboard_cache
    started = time.perf_counter()
    with _dashboard_cache_lock:
        _dashboard_cache = {**_dashboard_cache, "refreshing": True}

    error = None
    try:
        ping = _dashboard_ping_snapshot()
        users = _live_active_users()
        active_users = {
            "ok": True,
            "source": "live-connections",
            "users": users,
            "count": len(users),
        }
    except Exception as exc:
        error = str(exc)
        app.logger.warning("Could not refresh dashboard cache: %s", exc)
        with _dashboard_cache_lock:
            ping = _dashboard_cache.get("ping") or {"ok": False, "mode": sf.connection_mode(), "error": error}
            active_users = _dashboard_cache.get("activeUsers") or {"ok": True, "source": "memory", "users": [], "count": 0}

    with _dashboard_cache_lock:
        _dashboard_cache = {
            "ping": ping,
            "activeUsers": active_users,
            "generatedAt": _now_iso(),
            "durationMs": int((time.perf_counter() - started) * 1000),
            "refreshing": False,
            "error": error,
            "refreshCount": int((_dashboard_cache.get("refreshCount") or 0) + 1),
        }


def _dashboard_cache_loop():
    global _dashboard_cache_thread
    while True:
        with _dashboard_cache_lock:
            if not _dashboard_cache_enabled or not realtime_broker.client_count():
                _dashboard_cache_thread = None
                return
        _refresh_dashboard_cache_once()
        with _runtime_settings_lock:
            interval = max(5, int(_dashboard_refresh_seconds or config.REFRESH_SECONDS))
        _dashboard_cache_wake.wait(timeout=interval)
        _dashboard_cache_wake.clear()
        with _dashboard_cache_lock:
            if not _dashboard_cache_enabled:
                _dashboard_cache_thread = None
                return


def _start_dashboard_cache():
    global _dashboard_cache_enabled, _dashboard_cache_thread
    if not realtime_broker.client_count():
        return
    with _dashboard_cache_lock:
        _dashboard_cache_enabled = True
        if _dashboard_cache_thread and _dashboard_cache_thread.is_alive():
            return
        _dashboard_cache_thread = Thread(target=_dashboard_cache_loop, name="kumo-dashboard-refresh", daemon=True)
        thread = _dashboard_cache_thread
    thread.start()


def _stop_dashboard_cache():
    global _dashboard_cache_enabled
    with _dashboard_cache_lock:
        _dashboard_cache_enabled = False
    _dashboard_cache_wake.set()


def _set_dashboard_cache_enabled(enabled):
    if enabled:
        _start_dashboard_cache()
    else:
        _stop_dashboard_cache()


def _request_dashboard_cache_refresh():
    with _dashboard_cache_lock:
        enabled = bool(_dashboard_cache_enabled)
    if enabled:
        _dashboard_cache_wake.set()


def _dashboard_cache_snapshot():
    with _dashboard_cache_lock:
        return dict(_dashboard_cache)


def _dashboard_cache_diagnostics():
    with _dashboard_cache_lock:
        generated_at = _dashboard_cache.get("generatedAt")
        refreshing = bool(_dashboard_cache.get("refreshing"))
        duration_ms = _dashboard_cache.get("durationMs")
        error = _dashboard_cache.get("error")
        refresh_count = int(_dashboard_cache.get("refreshCount") or 0)
        enabled = bool(_dashboard_cache_enabled)
        thread_alive = bool(_dashboard_cache_thread and _dashboard_cache_thread.is_alive())
    with _runtime_settings_lock:
        refresh_seconds = int(_dashboard_refresh_seconds)
    return {
        "enabled": enabled,
        "threadAlive": thread_alive,
        "refreshing": refreshing,
        "refreshSeconds": refresh_seconds,
        "lastRefreshAt": generated_at,
        "lastDurationMs": duration_ms,
        "refreshCount": refresh_count,
        "lastError": error,
    }


def _runtime_refresh_settings():
    with _runtime_settings_lock:
        dashboard_seconds = int(_dashboard_refresh_seconds)
    return {
        "refreshSeconds": int(monitor_cache.refresh_seconds),
        "monitorRefreshSeconds": int(monitor_cache.refresh_seconds),
        "backendCacheRefreshSeconds": int(monitor_cache.refresh_seconds),
        "dashboardRefreshSeconds": dashboard_seconds,
    }


def _set_runtime_refresh_seconds(seconds):
    seconds = max(5, min(int(seconds or config.REFRESH_SECONDS), 300))
    monitor_cache.set_refresh_seconds(seconds)
    orchestration_cache.set_refresh_seconds(seconds)
    return _runtime_refresh_settings()


def _realtime_runtime_state():
    client_count = realtime_broker.client_count()
    monitor_state = monitor_cache.diagnostics()
    dashboard_state = _dashboard_cache_diagnostics()
    lease_state = _activity_lease_diagnostics()
    orchestration_state = orchestration_cache.diagnostics()
    polling_active = client_count > 0 and any(
        bool(state.get('enabled')) and (bool(state.get('threadAlive')) or bool(state.get('refreshing')))
        for state in (monitor_state, dashboard_state, orchestration_state))
    return {
        "clientCount": client_count,
        "clients": realtime_broker.client_details(),
        "pollingActive": polling_active,
        "monitorCache": monitor_state,
        "orchestrationCache": orchestration_state,
        "dashboardCache": dashboard_state,
        "activityLease": lease_state,
        "coordinator": status_coordinator.diagnostics(),
    }


def _record_interaction(action, actor=None, entity_type=None, entity_id=None, workflow_id=None,
                        run_id=None, status="SUCCESS", success=True, error_message=None,
                        payload=None, response=None):
    """Write one audit row to APP_USER_INTERACTIONS and update APP_USER_SESSIONS."""
    if not actor:
        actor = _actor_context()

    _persist_user_session(actor, source="interaction", last_action=action)

    if not _audit_enabled():
        return

    user_name = str(actor.get("userName") or "UNKNOWN")
    params = {
        "user_name": user_name,
        "display_name": actor.get("displayName") or user_name,
        "first_name": actor.get("firstName") or "",
        "last_name": actor.get("lastName") or "",
        "role_name": actor.get("roleName") or "Unknown role",
        "warehouse_name": actor.get("warehouseName") or "Not selected",
        "session_mode": actor.get("mode") or sf.connection_mode(),
        "caller_rights_active": bool(actor.get("callerRightsActive")),
        "caller_token_present": bool(actor.get("callerTokenPresent")),
        "app_version": getattr(config, "KUMO_APP_VERSION", "dev"),
        "request_method": request.method,
        "request_path": request.path,
        "action": action,
        "entity_type": entity_type or "APP",
        "entity_id": entity_id or workflow_id or "",
        "workflow_id": workflow_id or "",
        "run_id": run_id or "",
        "status": status,
        "success": bool(success),
        "http_status": 200 if success else 500,
        "error_message": str(error_message or "")[:8000],
        "payload_json": _json_dumps(payload or {}),
        "response_json": _json_dumps(response or {}),
        "client_ip": _client_ip(),
        "user_agent": _user_agent(),
    }

    sql = f"""
    INSERT INTO {config.T_APP_USER_INTERACTIONS} (
      INTERACTION_ID, EVENT_TS,
      USER_NAME, DISPLAY_NAME, FIRST_NAME, LAST_NAME, ROLE_NAME, WAREHOUSE_NAME,
      SESSION_MODE, CALLER_RIGHTS_ACTIVE, CALLER_TOKEN_PRESENT, APP_VERSION,
      REQUEST_METHOD, REQUEST_PATH, ACTION, ENTITY_TYPE, ENTITY_ID,
      WORKFLOW_ID, RUN_ID, STATUS, SUCCESS, HTTP_STATUS, ERROR_MESSAGE,
      PAYLOAD, RESPONSE, CLIENT_IP, USER_AGENT
    )
    SELECT
      UUID_STRING(), CURRENT_TIMESTAMP(),
      %(user_name)s, %(display_name)s, %(first_name)s, %(last_name)s, %(role_name)s, %(warehouse_name)s,
      %(session_mode)s, %(caller_rights_active)s, %(caller_token_present)s, %(app_version)s,
      %(request_method)s, %(request_path)s, %(action)s, %(entity_type)s, %(entity_id)s,
      %(workflow_id)s, %(run_id)s, %(status)s, %(success)s, %(http_status)s, %(error_message)s,
      PARSE_JSON(%(payload_json)s), PARSE_JSON(%(response_json)s), %(client_ip)s, %(user_agent)s
    """
    try:
        sf.execute_service(sql, params=params, use_warehouse=True, include_context=True)
    except Exception as exc:
        app.logger.warning("Could not persist app interaction audit row: %s", exc)


def _json_error(message, status=400):
    return jsonify({"ok": False, "error": str(message)}), status


def _request_activity_actor(resolve=False):
    if has_request_context() and not request.path.startswith('/api/'):
        return {"userName": "BACKEND", "displayName": "KUMO backend", "roleName": "Application service", "systemActor": True}
    actor = _client_actor()
    if actor:
        return actor
    # No shared service-mode cache may supply a browser user's identity.
    if has_request_context() and request.headers.get('Sf-Context-Current-User-Token'):
        with _session_cache_lock:
            session_info = dict((_session_cache.get(_session_cache_key()) or {}).get('session') or {})
        if not _identified_session(session_info) and resolve:
            try:
                session_info = _cached_session_context()
            except Exception as exc:
                app.logger.warning('Could not restore caller identity: %s', exc)
        if _identified_session(session_info):
            _register_client_actor(session_info)
            return session_info
    if (has_request_context() and request.path in ('/api/health', '/api/activity', TASK_PROTOTYPE_PREFIX + '/ready')
            and not _request_client_id() and not request.headers.get('Sf-Context-Current-User-Token')):
        return {"userName": "BACKEND", "displayName": "KUMO backend", "roleName": "Application service", "systemActor": True}
    if config.USE_MOCK:
        return _actor_context()
    if sf.connection_mode() == "password":
        user_name = config.SNOWFLAKE_USER or "UNKNOWN"
        return {"userName": user_name, "displayName": os.getenv("KUMO_DISPLAY_NAME", "").strip() or user_name,
                "roleName": config.SNOWFLAKE_ROLE or "Unknown role"}
    return {"userName": "UNIDENTIFIED", "displayName": "Unidentified client", "roleName": "Unknown role"}


def _action_actor_context():
    actor = _request_activity_actor(resolve=True)
    if not _identified_session(actor):
        raise PermissionError('Your user identity could not be verified. Reconnect and retry the action.')
    return actor


def _ensure_background_services():
    # Re-read the broker count under one lifecycle lock: concurrent connects and
    # disconnects can deliver their notifications in a different order.
    with _background_services_lock:
        # PostgreSQL observers must not activate Snowflake catalog/status readers.
        count = sum(client.get('orchestrationSource')!='POSTGRES' for client in realtime_broker.client_details())
        status_coordinator.set_client_count(count)
        if count:
            monitor_cache.start()
            orchestration_cache.start()
            _start_dashboard_cache()
        else:
            monitor_cache.stop()
            orchestration_cache.stop()
            _stop_dashboard_cache()


def _renew_activity_lease():
    # HTTP activity is diagnostic only. It must not start database pollers when
    # this instance has no connected SSE clients (including health/API polling).
    global _activity_lease_last_seen, _activity_lease_last_seen_at
    with _activity_lease_lock:
        _activity_lease_last_seen = time.monotonic()
        _activity_lease_last_seen_at = _now_iso()


@app.before_request
def bind_request_context():
    ingress_token = request.headers.get("Sf-Context-Current-User-Token")
    g.sf_token_handle = sf.set_ingress_user_token(ingress_token)
    g.caller_token_present = bool(ingress_token)
    if request.path.startswith("/api/") and request.path != "/api/health":
        _renew_activity_lease()
    g.activity_log_id = None
    if (config.POSTGRES_ENGINE_PRIMARY and request.method not in ('GET','HEAD','OPTIONS')
            and request.path.startswith('/api/orchestration/')
            and not request.path.startswith(TASK_PROTOTYPE_PREFIX)):
        return _json_error('PostgreSQL owns orchestration. Reload the Workflow page.',410)
    if (request.path.startswith('/api/') and request.path not in _CACHE_ONLY_PATHS
            and not request.path.startswith(TASK_PROTOTYPE_PREFIX)
            and not (request.path=='/api/events' and (config.POSTGRES_ENGINE_PRIMARY or request.args.get('orchestrationSource')=='POSTGRES')
                     and os.getenv('KUMO_TASK_PROTOTYPE_ENABLED','').lower()=='true' and config.ENVIRONMENT in ('DEV','TST'))
            and request.method != 'OPTIONS'):
        try:
            _ensure_environment()
        except Exception as exc:
            return _json_error('Environment configuration is unavailable: ' + str(exc), 503)
    if config.LEGACY_ENGINE_RETIRED and (
        (request.method not in ('GET', 'HEAD', 'OPTIONS') and (
            request.path.startswith('/api/workflows/') or request.path.startswith('/api/dependencies/')
            or request.path == '/api/settings/engine'))
        or request.path.endswith('/run-fallback')
    ):
        return _json_error('The old workflow engine is retired. Use Orchestration / Monitor or Workflow.', 410)
    if request.path not in ("/api/admin/activity-log", "/api/admin/activity-log/download", "/api/session"):
        category = "SYSTEM" if (not request.path.startswith('/api/') or request.path in (
            "/api/health", "/api/activity", TASK_PROTOTYPE_PREFIX + '/ready')) else "USER"
        g.activity_log_id = activity_journal.start(
            category,
            "HTTP_REQUEST",
            f"{request.method} {request.path}",
            actor=_request_activity_actor(resolve=category == "USER" and bool(_request_client_id())),
            details={"method": request.method, "path": request.path, "ipAddress": _client_ip()},
        )
    app.logger.info(
        "REQUEST method=%s path=%s caller_token_present=%s",
        request.method,
        request.path,
        bool(ingress_token),
    )


@app.after_request
def log_response(response):
    if (request.path.startswith('/api/orchestration/') and not request.path.startswith(TASK_PROTOTYPE_PREFIX)
            and request.method in ('POST', 'PUT', 'PATCH', 'DELETE')
            and response.status_code < 400 and not request.path.endswith('/dag-preview')):
        orchestration_cache.refresh_async(metadata=not request.path.endswith('/runs'))
    if request.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    elif response.mimetype == "text/html":
        response.headers["Cache-Control"] = "no-store"
    app.logger.info(
        "RESPONSE method=%s path=%s status=%s caller_token_present=%s",
        request.method,
        request.path,
        response.status_code,
        bool(getattr(g, "caller_token_present", False)),
    )
    activity_id = getattr(g, "activity_log_id", None)
    if activity_id:
        activity_journal.finish(
            activity_id,
            status="SUCCESS" if response.status_code < 400 else "FAILED",
            details={"httpStatus": response.status_code},
            actor=_request_activity_actor(),
        )
    return response


@app.teardown_request
def release_request_context(exception=None):
    token_handle = getattr(g, "sf_token_handle", None)
    if token_handle is not None:
        sf.reset_ingress_user_token(token_handle)


@app.route("/api/health")
def health():
    return jsonify(_health_snapshot())


@app.route("/api/activity")
def activity():
    return jsonify({"ok": True, **_activity_lease_diagnostics()})


@app.route("/api/admin/activity-log")
def admin_activity_log():
    limit = max(1, min(int(request.args.get("limit") or 500), 2000))
    return jsonify({
        "ok": True,
        "activities": activity_journal.snapshot(limit),
        **activity_journal.diagnostics(),
        "generatedAt": _now_iso(),
    })


@app.route("/api/admin/activity-log/download")
def download_activity_log():
    rows = activity_journal.snapshot_all()
    lines = []
    for item in rows:
        actor = item.get("actor") or {}
        details = item.get("details") or {}
        duration = "-" if item.get("durationMs") is None else f"{item.get('durationMs')}ms"
        line = " ".join([
            str(item.get("startedAt") or "-"),
            f"[{item.get('category') or 'APPLICATION'}]",
            str(item.get("status") or "UNKNOWN"),
            duration,
            str(actor.get("userName") or actor.get("displayName") or "BACKEND"),
            str(item.get("action") or "ACTIVITY"),
            str(item.get("label") or ""),
            json.dumps(details, default=str, separators=(",", ":")),
        ])
        if item.get("error"):
            line += f" error={json.dumps(str(item.get('error')))}"
        lines.append(line)
    body = "\n".join(lines) + ("\n" if lines else "")
    filename = datetime.now(timezone.utc).strftime("kumo-application-log-%Y%m%d-%H%M%SZ.log")
    return Response(
        body,
        mimetype="text/plain",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _health_snapshot():
    return {
        "ok": True,
        "app": "KUMO Monitor",
        **_build_info(),
        "mock": bool(config.USE_MOCK),
        "snowflakeConfigured": sf.is_configured(),
        "snowflakeConnectionMode": sf.connection_mode(),
        "callerTokenPresent": sf.caller_token_present(),
        "refreshSeconds": _runtime_refresh_settings()["refreshSeconds"],
        "db": config.DB,
        "schema": config.SCHEMA,
        "environment": config.ENVIRONMENT or None,
        "deploymentEnvironment": config.DEPLOYMENT_ENVIRONMENT or None,
        "legacyEngineRetired": config.LEGACY_ENGINE_RETIRED,
        "postgresEnginePrimary": config.POSTGRES_ENGINE_PRIMARY,
        "environmentReady": _environment_ready,
        "environmentError": _environment_error,
        "streamDispatchEnabled": config.STREAM_DISPATCH_ENABLED,
        "taskPrototypeEnabled": os.getenv('KUMO_TASK_PROTOTYPE_ENABLED','').lower() == 'true' and config.ENVIRONMENT in ('DEV','TST'),
        "objectContext": {
            "environment": config.ENVIRONMENT or None,
            "environmentTable": config.T_APPLICATION_PARAMETERS,
            "engineNamespace": config.APP_NAMESPACE,
            "metadataNamespace": config.METADATA_NAMESPACE,
            "orchestrationNamespace": config.ORCHESTRATION_NAMESPACE,
            "limDatabase": config.LIM_DATABASE,
            "limReadinessSource": config.LIM_READINESS_SOURCE,
            "limRole": config.LIM_ROLE,
            "rawLimNamespace": config.RAW_NAMESPACE,
            "rawLimMetaTable": config.RAW_LIM_META_TABLE,
            "rawLimPkgGroupSourceTable": config.T_RAW_LIM_PKG_GROUP_SOURCE,
        },
        "processMemory": _process_memory_snapshot(),
        "backendCaches": _backend_cache_snapshot(),
    }


@app.route("/api/settings/refresh", methods=["GET", "PATCH"])
def refresh_settings():
    if request.method == "GET":
        return jsonify({"ok": True, **_runtime_refresh_settings()})
    payload = request.get_json(silent=True) or {}
    seconds = payload.get("seconds") or payload.get("refreshSeconds")
    return jsonify({"ok": True, **_set_runtime_refresh_seconds(seconds)})


@app.route("/api/settings/engine", methods=["GET", "PATCH"])
def engine_settings():
    payload = request.get_json(silent=True) if request.method == "PATCH" else None
    if request.method == "PATCH" and (not isinstance(payload, dict) or not isinstance(payload.get("enabled"), bool)):
        return _json_error("enabled must be a boolean", 400)

    task_fqn = f"{config.APP_NAMESPACE}.TASK_WF_MASTER_DISPATCHER"
    if not config.USE_MOCK and not sf.is_configured():
        return _json_error("Snowflake is not configured; engine controls are unavailable.", 503)

    actor = _actor_context() if request.method == "PATCH" else None
    action = ("RESUME_ENGINE" if payload["enabled"] else "SUSPEND_ENGINE") if payload else None
    try:
        if config.USE_MOCK:
            engine = {**MOCK_MONITOR["engine"], "taskFqn": task_fqn}
            engine.setdefault("state", "STARTED" if engine["status"] == "RUNNING" else "SUSPENDED")
            if payload is not None:
                engine.update(state="STARTED" if payload["enabled"] else "SUSPENDED",
                              status="RUNNING" if payload["enabled"] else "STOPPED")
                MOCK_MONITOR["engine"] = engine
        elif payload is not None:
            engine = repo.set_engine_enabled(payload["enabled"])
        else:
            engine = repo.get_engine_state(refresh=True, raise_on_error=True)

        response = {"ok": True, "source": "mock" if config.USE_MOCK else "snowflake", "engine": engine}
        if payload is not None:
            monitor_cache.refresh_async()
            _record_interaction(action, actor=actor, entity_type="TASK", entity_id=task_fqn,
                                payload=payload, response=response)
        return jsonify(response)
    except Exception as exc:
        if payload is not None:
            _record_interaction(action, actor=actor, entity_type="TASK", entity_id=task_fqn,
                                payload=payload, status="FAILED", success=False, error_message=str(exc))
        return _json_error(exc, 500)


@app.route("/api/session")
def session_context():
    if config.USE_MOCK or not sf.is_configured():
        session_info = {
            "ok": True,
            "displayName": "Andreas Larsson",
            "firstName": "Andreas",
            "lastName": "Larsson",
            "userName": "ANDREAS",
            "roleName": "KUMO_ADMIN_ROLE",
            "warehouseName": config.SNOWFLAKE_WAREHOUSE or config.DEFAULT_TASK_WAREHOUSE,
            "mode": "mock",
            "callerRightsActive": False,
            "callerTokenPresent": False,
        }
        _register_client_actor(session_info)
        return jsonify(session_info)
    try:
        session_info = _cached_session_context()
        # Session lookup is a read-only bootstrap request. Keep presence in memory,
        # but do not block the response on redundant Snowflake audit writes. Actual
        # user actions are still persisted by _record_interaction().
        _register_active_user(session_info, source="session")
        _register_client_actor(session_info)
        return jsonify({"ok": True, **session_info, "activeUsers": _live_active_users()})
    except Exception as exc:
        return jsonify({
            "ok": False,
            "error": str(exc),
            "displayName": "KUMO user",
            "firstName": "",
            "lastName": "",
            "userName": "UNKNOWN",
            "roleName": "Unknown role",
            "warehouseName": config.SNOWFLAKE_WAREHOUSE or "",
            "mode": sf.connection_mode(),
            "callerRightsActive": sf.connection_mode() == "spcs-caller-oauth",
            "callerTokenPresent": sf.caller_token_present(),
        }), 200


@app.route("/api/users/active")
def active_users():
    active_users = _live_active_users()
    return jsonify({
        "ok": True,
        "source": "live-connections",
        "users": active_users,
        "count": len(active_users),
        "cached": False,
        "generatedAt": _now_iso(),
    })


@app.route("/api/snowflake/ping")
def snowflake_ping():
    snapshot = _dashboard_cache_snapshot()
    return jsonify({**(snapshot.get("ping") or {}), "cached": True, "cacheGeneratedAt": snapshot.get("generatedAt")}), 200


@app.route("/api/dashboard")
def dashboard():
    cache = _dashboard_cache_snapshot()
    active_users = _live_active_users()
    engine_health = None
    if config.POSTGRES_ENGINE_PRIMARY:
        from task_engine.integration import store, encode
        from task_engine.monitor import Monitor
        from task_engine.runtime import readiness
        db = None
        try:
            db = store()
            monitor_payload = encode(Monitor(db).payload())
        except Exception as exc:
            app.logger.warning("Dashboard PostgreSQL read failed: %s", type(exc).__name__)
            monitor_payload = dict(ok=False, source='POSTGRES', rows=[], error='PostgreSQL workflow data is unavailable')
        try:
            if db is None:
                raise ConnectionError("PostgreSQL is not configured")
            engine_health = readiness(db)
        except Exception as exc:
            app.logger.warning("Dashboard readiness read failed: %s", type(exc).__name__)
            engine_health = dict(ok=False, source='POSTGRES', error='PostgreSQL health checks are unavailable',
                checks=dict(database=False, schema=None, configuration=None, worker=None, scheduler=None))
    else:
        monitor_payload = orchestration_cache.get()
    return jsonify({
        "ok": not bool(monitor_payload.get('error')),
        "source": "POSTGRES" if config.POSTGRES_ENGINE_PRIMARY else "server-cache",
        "engineHealth": engine_health,
        "health": _health_snapshot(),
        # Identity is intentionally loaded once from /api/session. Dashboard
        # polling reads PostgreSQL or the shared cache, never Snowflake.
        "session": None,
        "ping": dict(mode="ON_DEMAND", status="ON_DEMAND") if config.POSTGRES_ENGINE_PRIMARY else cache.get("ping") or {},
        "activeUsers": {
            "ok": True,
            "source": "live-connections",
            "users": active_users,
            "count": len(active_users),
        },
        "settings": _runtime_refresh_settings(),
        "realtime": _realtime_runtime_state(),
        "monitor": monitor_payload,
        "cache": {
            "dashboardGeneratedAt": cache.get("generatedAt"),
            "dashboardDurationMs": cache.get("durationMs"),
            "dashboardRefreshing": bool(cache.get("refreshing")),
            "dashboardError": None if config.POSTGRES_ENGINE_PRIMARY else cache.get("error"),
            "dashboardRefreshCount": int(cache.get("refreshCount") or 0),
            "monitorGeneratedAt": monitor_payload.get("generatedAt") if isinstance(monitor_payload, dict) else None,
        },
        "generatedAt": _now_iso(),
    })


@app.route("/api/monitor")
def monitor():
    payload = monitor_cache.get()
    _reconcile_live_run_locks(payload)
    return jsonify(payload)


@app.route("/api/monitor/refresh", methods=["POST"])
def refresh_monitor():
    payload = monitor_cache.refresh_async()
    _reconcile_live_run_locks(payload)
    return jsonify({**payload, "refreshQueued": True})


@app.route("/api/workflow-flow")
@app.route("/api/orchestration/flow")
def workflow_flow():
    if config.USE_MOCK or not sf.is_configured():
        return jsonify({"ok": True, "source": "mock", "workflows": [], "jobs": [], "dependencies": []})
    try:
        with sf.connection_scope(force_service=True):
            catalog = orchestration.read_catalog()
            enabled_workflows = {row['WORKFLOW_ID'] for row in catalog['workflows'] if row['IS_ENABLED']}
            jobs = [row for row in orchestration.assignments(catalog)
                    if row['CHILD_WORKFLOW_ID'] in enabled_workflows and row['IS_ENABLED'] and row['JOB_IS_ENABLED']]
            dependencies = [{**row, 'DEPENDENCY_ID': row['WORKFLOW_DEPENDENCY_ID']}
                            for row in catalog['records'] if not row.get('JOB_ID') and row.get('PARENT_WORKFLOW_ID')
                            and row['IS_ENABLED'] and row['CHILD_WORKFLOW_ID'] in enabled_workflows
                            and row['PARENT_WORKFLOW_ID'] in enabled_workflows]
        return jsonify(dict(ok=True, source=config.ORCHESTRATION_NAMESPACE,
                            workflows=[row for row in catalog['workflows'] if row['WORKFLOW_ID'] in enabled_workflows],
                            jobs=jobs, dependencies=dependencies, generatedAt=_now_iso()))
    except Exception as exc:
        return _json_error(exc, 500)


@app.route("/api/orchestration/catalog")
def orchestration_catalog():
    if config.USE_MOCK or not sf.is_configured():
        return jsonify({"ok": True, "source": "mock", "workflows": [], "jobs": [], "assignments": []})
    try:
        with sf.connection_scope(force_service=True):
            catalog = orchestration.read_catalog()
            assignments = orchestration.assignments(catalog)
            workflows = [{**row, 'JOB_COUNT': sum(item['WORKFLOW_ID'] == row['WORKFLOW_ID'] for item in assignments)} for row in catalog['workflows']]
            jobs = [{**row, 'WORKFLOW_COUNT': sum(item['JOB_ID'] == row['JOB_ID'] for item in assignments)} for row in catalog['jobs']]
        return jsonify(dict(ok=True, source=config.ORCHESTRATION_NAMESPACE, workflows=workflows,
                            jobs=jobs, assignments=assignments, revision=orchestration.revision(catalog),
                            warnings=catalog.get('warnings', []), generatedAt=_now_iso()))
    except Exception as exc:
        return _json_error(exc, 500)


@app.route('/api/orchestration/configuration/layout', methods=['GET', 'PUT'])
def orchestration_configuration_layout():
    import dependency_layout
    if config.USE_MOCK or not sf.is_configured():
        return _json_error('Connect to Snowflake to save the shared layout.', 503)
    try:
        actor = _actor_context().get('userName') if request.method == 'PUT' else None
        with sf.connection_scope(force_service=True):
            result = dependency_layout.read_snowflake() if request.method == 'GET' else dependency_layout.save_snowflake(request.get_json(silent=True), actor)
        return jsonify(result)
    except dependency_layout.LayoutConflict as exc:
        return _json_error(exc, 409)
    except ValueError as exc:
        return _json_error(exc, 400)
    except Exception as exc:
        return _json_error(exc, 500)


@app.route("/api/orchestration/configuration", methods=["GET", "PUT"])
def orchestration_configuration():
    if config.USE_MOCK or not sf.is_configured():
        return _json_error('Connect to Snowflake to edit workflow and job configuration.', 503)
    try:
        with sf.connection_scope(force_service=True):
            if request.method == 'GET':
                return jsonify(orchestration.payload())
            body = request.get_json(silent=True) or {}
            if not isinstance(body, dict):
                raise ValueError('A JSON object is required')
            return jsonify(orchestration.save(body.get('rows'), body.get('revision')))
    except orchestration.ConfigurationConflict as exc:
        return _json_error(exc, 409)
    except ValueError as exc:
        return _json_error(exc, 400)
    except Exception as exc:
        return _json_error(exc, 500)


@app.route('/api/orchestration/job-order', methods=['PUT'])
def orchestration_job_order():
    if config.USE_MOCK or not sf.is_configured():
        return _json_error('Connect to Snowflake to edit workflow jobs.', 503)
    try:
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            raise ValueError('A JSON object is required')
        with sf.connection_scope(force_service=True):
            return jsonify(orchestration.save_orders(body.get('orders'), body.get('revision')))
    except orchestration.ConfigurationConflict as exc:
        return _json_error(exc, 409)
    except ValueError as exc:
        return _json_error(exc, 400)
    except Exception as exc:
        return _json_error(exc, 500)


@contextmanager
def _orchestration_write_scope():
    with sf.connection_scope(force_service=True):
        sf.execute_service('BEGIN')
        try:
            orchestration.lock_configuration()
            yield
            sf.execute_service('COMMIT')
        except Exception:
            sf.execute_service('ROLLBACK')
            raise


def _orchestration_workflow_values(payload):
    name = str(payload.get("workflowName") or "").strip()
    if not name:
        raise ValueError("Workflow name is required")
    schedule = str(payload.get("schedule") or "").strip()
    schedule_enabled = bool(payload.get("scheduleEnabled", False))
    if schedule_enabled and not schedule:
        raise ValueError("An enabled schedule requires a cron expression")
    job_execution_mode = payload.get('jobExecutionMode', 'SEQUENTIAL')
    if job_execution_mode not in ('SEQUENTIAL', 'PARALLEL'):
        raise ValueError('Job execution must be SEQUENTIAL or PARALLEL')
    return {
        "name": name,
        "group": str(payload.get("workflowGroup") or "").strip() or None,
        "description": str(payload.get("description") or "").strip() or None,
        "schedule": schedule or None,
        "timezone": str(payload.get("scheduleTimezone") or "UTC").strip() or "UTC",
        "schedule_enabled": schedule_enabled,
        "manual": bool(payload.get("allowManualTrigger", True)),
        "external": bool(payload.get("allowExternalTrigger", False)),
        "enabled": bool(payload.get("enabled", True)),
        "job_execution_mode": job_execution_mode,
    }


def _orchestration_job_values(payload):
    validate_definition(payload)
    name = str(payload.get("jobName") or "").strip()
    job_type = str(payload.get("jobType") or "SQL").strip().upper()
    job_layer = str(payload.get("jobLayer") or "GENERAL").strip().upper()
    if not name:
        raise ValueError("Job name is required")
    if job_type not in {"SQL", "DBT", "COMMAND"}:
        raise ValueError("Job type must be SQL, DBT or COMMAND")
    if job_layer not in {"RAW", "SDL", "EDV", "BDL", "GENERAL"}:
        raise ValueError("Job layer must be RAW, SDL, EDV, BDL or GENERAL")
    sql_command = str(payload.get("sqlCommand") or "").strip() or None
    dbt_command = str(payload.get("dbtCommand") or "").strip() or None
    command_line = str(payload.get("commandLine") or "").strip() or None
    if job_type == "SQL" and not sql_command:
        raise ValueError("A SQL job requires SQL command text")
    if job_type == "DBT" and not dbt_command:
        raise ValueError("A DBT job requires a DBT command")
    if job_type == "COMMAND" and not command_line:
        raise ValueError("A command job requires a command line")
    timeout = payload.get("timeoutSeconds")
    timeout = int(timeout) if str(timeout or "").strip() else None
    if timeout is not None and timeout < 1:
        raise ValueError("Timeout must be greater than zero")
    return {
        "name": name,
        "description": str(payload.get("description") or "").strip() or None,
        "job_type": job_type,
        "job_layer": job_layer,
        "command_line": command_line if job_type == "COMMAND" else None,
        "sql_command": sql_command if job_type == "SQL" else None,
        "dbt_command": dbt_command if job_type == "DBT" else None,
        "dbt_target": str(payload.get("dbtTarget") or DBT_TARGET_TEMPLATE).strip() if job_type == "DBT" else None,
        "dbt_workspace": str(payload.get("dbtWorkspace") or "").strip() or None,
        "dbt_project_fqn": str(payload.get("dbtProjectFqn") or DBT_PROJECT_TEMPLATE).strip() if job_type == "DBT" else None,
        "timeout": timeout,
        "enabled": bool(payload.get("enabled", True)),
    }


@app.route("/api/orchestration/workflows", methods=["POST"])
def create_orchestration_workflow():
    payload = request.get_json(silent=True) or {}
    try:
        values = _orchestration_workflow_values(payload)
        workflow_id = str(uuid.uuid4())
        entry_job_id = str(payload.get('entryJobId') or '').strip()
        with sf.connection_scope(force_service=True):
            if entry_job_id:
                job = sf.query_one_service(f"SELECT COUNT(*) AS CNT FROM {config.T_ORCHESTRATION_JOB} WHERE JOB_ID = %(job_id)s", {'job_id': entry_job_id})
                if int(job.get('CNT') or 0) != 1:
                    raise ValueError('Entry job was not found in the Job catalog')
            duplicate = sf.query_one_service(f"SELECT COUNT(*) AS CNT FROM {config.T_ORCHESTRATION_WORKFLOW} WHERE UPPER(WORKFLOW_NAME) = UPPER(%(name)s)", values)
            if int(duplicate.get("CNT") or 0):
                raise ValueError("A workflow with this name already exists")
            sf.execute_service("BEGIN")
            try:
                orchestration.lock_configuration()
                if entry_job_id:
                    job = sf.query_one_service(f"SELECT COUNT(*) AS CNT FROM {config.T_ORCHESTRATION_JOB} WHERE JOB_ID = %(job_id)s", {'job_id': entry_job_id})
                    if int(job.get('CNT') or 0) != 1:
                        raise ValueError('Entry job was not found in the Job catalog')
                sf.execute_service(f"""
                    INSERT INTO {config.T_ORCHESTRATION_WORKFLOW} (
                        WORKFLOW_ID, WORKFLOW_NAME, WORKFLOW_GROUP, DESCRIPTION,
                        SCHEDULE, SCHEDULE_TIMEZONE, IS_SCHEDULE_ENABLED,
                        ALLOW_MANUAL_TRIGGER, ALLOW_EXTERNAL_TRIGGER, IS_ENABLED,
                        EXTERNAL_TRIGGERS, WAREHOUSE_NAME, JOB_EXECUTION_MODE
                    ) SELECT
                        %(workflow_id)s, %(name)s, %(group)s, %(description)s,
                        %(schedule)s, %(timezone)s, %(schedule_enabled)s,
                        %(manual)s, %(external)s, %(enabled)s,
                        ARRAY_CONSTRUCT_COMPACT(
                            IFF(%(schedule_enabled)s, 'SCHEDULE', NULL),
                            IFF(%(external)s, 'EXTERNAL', NULL)
                        ), %(task_warehouse)s, %(job_execution_mode)s

                """, {**values, "workflow_id": workflow_id, "task_warehouse": config.DEFAULT_TASK_WAREHOUSE})
                orchestration.add_workflow(workflow_id, entry_job_id)
                sf.execute_service("COMMIT")
            except Exception:
                sf.execute_service("ROLLBACK")
                raise
            from orchestration_schedules import after_catalog_write
            schedule_result = after_catalog_write(workflow_id)
        return jsonify({"ok": True, "workflowId": workflow_id, **schedule_result})
    except ValueError as exc:
        return _json_error(exc, 400)
    except Exception as exc:
        return _json_error(exc, 500)


@app.route("/api/orchestration/workflows/<workflow_id>", methods=["PATCH"])
def update_orchestration_workflow(workflow_id):
    payload = request.get_json(silent=True) or {}
    try:
        values = _orchestration_workflow_values(payload)
        with sf.connection_scope(force_service=True):
            exists = sf.query_one_service(f"SELECT COUNT(*) AS CNT FROM {config.T_ORCHESTRATION_WORKFLOW} WHERE WORKFLOW_ID = %(workflow_id)s", {"workflow_id": workflow_id})
            if int(exists.get("CNT") or 0) != 1:
                return _json_error("Workflow not found", 404)
            duplicate = sf.query_one_service(f"SELECT COUNT(*) AS CNT FROM {config.T_ORCHESTRATION_WORKFLOW} WHERE UPPER(WORKFLOW_NAME) = UPPER(%(name)s) AND WORKFLOW_ID <> %(workflow_id)s", {**values, "workflow_id": workflow_id})
            if int(duplicate.get("CNT") or 0):
                raise ValueError("A workflow with this name already exists")
            sf.execute_service("BEGIN")
            try:
                orchestration.lock_configuration()
                sf.execute_service(f"""
                    UPDATE {config.T_ORCHESTRATION_WORKFLOW} SET
                        WORKFLOW_NAME = %(name)s,
                        WORKFLOW_GROUP = %(group)s,
                        JOB_EXECUTION_MODE = %(job_execution_mode)s,
                        DESCRIPTION = %(description)s,
                        SCHEDULE = %(schedule)s,
                        SCHEDULE_TIMEZONE = %(timezone)s,
                        IS_SCHEDULE_ENABLED = %(schedule_enabled)s,
                        ALLOW_MANUAL_TRIGGER = %(manual)s,
                        ALLOW_EXTERNAL_TRIGGER = %(external)s,
                        EXTERNAL_TRIGGERS = ARRAY_CONSTRUCT_COMPACT(
                            IFF(%(schedule_enabled)s, 'SCHEDULE', NULL),
                            IFF(%(external)s, 'EXTERNAL', NULL)
                        ),
                        IS_ENABLED = %(enabled)s,
                        UPDATED_AT = CURRENT_TIMESTAMP(),
                        UPDATED_BY = CURRENT_USER()
                    WHERE WORKFLOW_ID = %(workflow_id)s
                """, {**values, "workflow_id": workflow_id})
                sf.execute_service("COMMIT")
            except Exception:
                sf.execute_service("ROLLBACK")
                raise
            from orchestration_schedules import after_catalog_write
            schedule_result = after_catalog_write(workflow_id)
        return jsonify({"ok": True, "workflowId": workflow_id, **schedule_result})
    except ValueError as exc:
        return _json_error(exc, 400)
    except Exception as exc:
        return _json_error(exc, 500)


@app.route("/api/orchestration/workflows/<workflow_id>", methods=["DELETE"])
def delete_orchestration_workflow(workflow_id):
    try:
        with sf.connection_scope(force_service=True):
            with _orchestration_write_scope():
                exists = sf.query_one_service(f"SELECT COUNT(*) AS CNT FROM {config.T_ORCHESTRATION_WORKFLOW} WHERE WORKFLOW_ID = %(workflow_id)s", {"workflow_id": workflow_id})
                if int(exists.get("CNT") or 0) != 1:
                    return _json_error("Workflow not found", 404)
                assigned = sf.query_one_service(f"SELECT COUNT(*) AS CNT FROM {config.T_ORCHESTRATION_DEPENDENCY} WHERE WORKFLOW_ID = %(workflow_id)s AND JOB_ID IS NOT NULL", {"workflow_id": workflow_id})
                assigned_count = int(assigned.get("CNT") or 0)
                if assigned_count:
                    return _json_error(f"This workflow cannot be deleted because it contains {assigned_count} job{'s' if assigned_count != 1 else ''}", 409)
                children = sf.query_one_service(f"SELECT COUNT(*) AS CNT FROM {config.T_ORCHESTRATION_DEPENDENCY} WHERE JOB_ID IS NULL AND (PARENT_ID = %(workflow_id)s OR (WORKFLOW_ID = %(workflow_id)s AND PARENT_ID IS NOT NULL))", {"workflow_id": workflow_id})
                if int(children.get('CNT') or 0):
                    return _json_error('Remove every parent and child workflow dependency before deleting this workflow', 409)
                from orchestration_engine import installed
                if installed():
                    pending = sf.query_one_service(f"SELECT COUNT(*) AS CNT FROM {config.T_ORCHESTRATION_EXECUTION_LOG} WHERE WORKFLOW_ID = %(workflow_id)s AND JOB_ID IS NULL AND STATUS IN ('QUEUED','CLAIMED','RUNNING')", {'workflow_id': workflow_id})
                    if int(pending.get('CNT') or 0):
                        return _json_error('Wait for queued or active executions before deleting this workflow', 409)
                sf.execute_service(f"DELETE FROM {config.T_ORCHESTRATION_DEPENDENCY} WHERE WORKFLOW_ID = %(workflow_id)s", {"workflow_id": workflow_id})
                sf.execute_service(f"DELETE FROM {config.T_ORCHESTRATION_WORKFLOW} WHERE WORKFLOW_ID = %(workflow_id)s", {"workflow_id": workflow_id})
            cleanup = {}
            if config.ORCHESTRATION_RUNS_ENABLED and not config.USE_MOCK:
                from orchestration_schedules import remove_scheduler
                try:
                    with sf.connection_scope(force_service=True):
                        remove_scheduler(workflow_id)
                except Exception as exc:
                    cleanup['warning'] = 'Workflow deleted, but its scheduler needs cleanup: ' + str(exc)
            return jsonify({"ok": True, "workflowId": workflow_id, "deleted": True, **cleanup})

    except Exception as exc:
        return _json_error(exc, 500)


@app.route("/api/orchestration/jobs", methods=["POST"])
def create_orchestration_job():
    payload = request.get_json(silent=True) or {}
    try:
        values = _orchestration_job_values(payload)
        job_id = str(uuid.uuid4())
        with _orchestration_write_scope():
            duplicate = sf.query_one_service(f"SELECT COUNT(*) AS CNT FROM {config.T_ORCHESTRATION_JOB} WHERE UPPER(JOB_NAME) = UPPER(%(name)s)", values)
            if int(duplicate.get("CNT") or 0):
                raise ValueError("A job with this name already exists")
            workflow_id = payload.get('workflowId')
            catalog = None
            if workflow_id:
                catalog = orchestration.read_catalog()
                orchestration.check_revision(catalog, payload.get('revision'))
            sf.execute_service(f"""
                INSERT INTO {config.T_ORCHESTRATION_JOB} (
                    JOB_ID, JOB_NAME, DESCRIPTION, JOB_TYPE, JOB_LAYER, COMMAND_LINE,
                    SQL_COMMAND, DBT_COMMAND, DBT_TARGET, DBT_WORKSPACE,
                    DBT_PROJECT_FQN, TIMEOUT_SECONDS, IS_ENABLED
                ) VALUES (
                    %(job_id)s, %(name)s, %(description)s, %(job_type)s, %(job_layer)s, %(command_line)s,
                    %(sql_command)s, %(dbt_command)s, %(dbt_target)s, %(dbt_workspace)s,
                    %(dbt_project_fqn)s, %(timeout)s, %(enabled)s
                )
            """, {**values, "job_id": job_id})
            if catalog is not None:
                members = [row['JOB_ID'] for row in orchestration.assignments(catalog) if row['WORKFLOW_ID'] == workflow_id]
                catalog['jobs'].append({'JOB_ID': job_id})
                orchestration.apply_orders(catalog, [{'workflowId': workflow_id, 'jobIds': members + [job_id]}])
        return jsonify({"ok": True, "jobId": job_id})
    except orchestration.ConfigurationConflict as exc:
        return _json_error(exc, 409)
    except ValueError as exc:
        return _json_error(exc, 400)
    except Exception as exc:
        return _json_error(exc, 500)


@app.route("/api/orchestration/jobs/<job_id>", methods=["PATCH"])
def update_orchestration_job(job_id):
    payload = request.get_json(silent=True) or {}
    try:
        values = _orchestration_job_values(payload)
        with _orchestration_write_scope():
            exists = sf.query_one_service(f"SELECT COUNT(*) AS CNT FROM {config.T_ORCHESTRATION_JOB} WHERE JOB_ID = %(job_id)s", {"job_id": job_id})
            if int(exists.get("CNT") or 0) != 1:
                return _json_error("Job not found", 404)
            duplicate = sf.query_one_service(f"SELECT COUNT(*) AS CNT FROM {config.T_ORCHESTRATION_JOB} WHERE UPPER(JOB_NAME) = UPPER(%(name)s) AND JOB_ID <> %(job_id)s", {**values, "job_id": job_id})
            if int(duplicate.get("CNT") or 0):
                raise ValueError("A job with this name already exists")
            sf.execute_service(f"""
                UPDATE {config.T_ORCHESTRATION_JOB} SET
                    JOB_NAME = %(name)s,
                    DESCRIPTION = %(description)s,
                    JOB_TYPE = %(job_type)s,
                    JOB_LAYER = %(job_layer)s,
                    COMMAND_LINE = %(command_line)s,
                    SQL_COMMAND = %(sql_command)s,
                    DBT_COMMAND = %(dbt_command)s,
                    DBT_TARGET = %(dbt_target)s,
                    DBT_WORKSPACE = %(dbt_workspace)s,
                    DBT_PROJECT_FQN = %(dbt_project_fqn)s,
                    TIMEOUT_SECONDS = %(timeout)s,
                    IS_ENABLED = %(enabled)s,
                    UPDATED_AT = CURRENT_TIMESTAMP(),
                    UPDATED_BY = CURRENT_USER()
                WHERE JOB_ID = %(job_id)s
            """, {**values, "job_id": job_id})
        return jsonify({"ok": True, "jobId": job_id})
    except ValueError as exc:
        return _json_error(exc, 400)
    except Exception as exc:
        return _json_error(exc, 500)


@app.route("/api/orchestration/jobs/<job_id>", methods=["DELETE"])
def delete_orchestration_job(job_id):
    try:
        with _orchestration_write_scope():
            exists = sf.query_one_service(f"SELECT COUNT(*) AS CNT FROM {config.T_ORCHESTRATION_JOB} WHERE JOB_ID = %(job_id)s", {"job_id": job_id})
            if int(exists.get("CNT") or 0) != 1:
                return _json_error("Job not found", 404)
            assigned = sf.query_one_service(f"""
                SELECT COUNT(*) AS CNT
                FROM {config.T_ORCHESTRATION_DEPENDENCY}
                WHERE JOB_ID = %(job_id)s OR (PARENT_ID = %(job_id)s AND JOB_ID IS NOT NULL)
            """, {"job_id": job_id})
            assigned_count = int(assigned.get("CNT") or 0)
            if assigned_count:
                return _json_error(f"This job cannot be deleted because it is used by {assigned_count} workflow assignment{'s' if assigned_count != 1 else ''}", 409)
            sf.execute_service(f"DELETE FROM {config.T_ORCHESTRATION_JOB} WHERE JOB_ID = %(job_id)s", {"job_id": job_id})
        return jsonify({"ok": True, "jobId": job_id, "deleted": True})
    except Exception as exc:
        return _json_error(exc, 500)


@app.route("/api/dependencies")
def dependencies():
    workflow_id = str(request.args.get("workflowId") or "").strip()
    if config.USE_MOCK or not sf.is_configured():
        workflows = [{
            "workflowId": row["workflowId"],
            "workflowName": row["workflowName"],
            "workflowGroup": row.get("workflowGroup", ""),
        } for row in MOCK_MONITOR["workflows"]]
        return jsonify({"ok": True, "workflows": workflows, "models": [], "rules": []})
    try:
        return jsonify({"ok": True, **repo.load_dependency_editor(workflow_id or None)})
    except Exception as exc:
        return _json_error(exc, 500)


@app.route("/api/dependencies/rules", methods=["POST", "PATCH"])
def dependency_rules():
    payload = request.get_json(silent=True) or {}
    if config.USE_MOCK or not sf.is_configured():
        return jsonify({"ok": True, "rule": payload})
    try:
        rule = repo.save_dependency_rule(payload, create=request.method == "POST")
        return jsonify({"ok": True, "rule": rule})
    except ValueError as exc:
        return _json_error(exc, 400)
    except Exception as exc:
        return _json_error(exc, 500)


@app.route("/api/dependencies/rules", methods=["DELETE"])
def delete_dependency_rule():
    payload = request.get_json(silent=True) or {}
    if config.USE_MOCK or not sf.is_configured():
        return jsonify({"ok": True})
    try:
        repo.delete_dependency_rule(payload.get("workflowId"), payload.get("dependeeId"))
        return jsonify({"ok": True})
    except ValueError as exc:
        return _json_error(exc, 400)
    except Exception as exc:
        return _json_error(exc, 500)


@app.route("/api/dependencies/verify", methods=["POST"])
def verify_dependency_rules():
    payload = request.get_json(silent=True) or {}
    if config.USE_MOCK or not sf.is_configured():
        return jsonify({"ok": True, "workflowId": payload.get("workflowId"), "rows": []})
    try:
        rows = repo.verify_dependency_rules(payload.get("workflowId"))
        return jsonify({
            "ok": True,
            "workflowId": payload.get("workflowId"),
            "resultRuleset": bool(rows) and all(row["resultRuleset"] for row in rows),
            "rows": rows,
        })
    except ValueError as exc:
        return _json_error(exc, 400)
    except Exception as exc:
        return _json_error(exc, 500)


@app.route("/api/application-parameters")
def application_parameters():
    if config.USE_MOCK or not sf.is_configured():
        return jsonify({"ok": True, "instanceName": "DEFAULT", "parameters": []})
    try:
        instance_name = request.args.get("instanceName") or "DEFAULT"
        return jsonify({"ok": True, "instanceName": instance_name, "parameters": repo.load_application_parameters(instance_name)})
    except Exception as exc:
        return _json_error(exc, 500)


@app.route("/api/application-parameters/items", methods=["POST", "PATCH", "DELETE"])
def application_parameter_items():
    payload = request.get_json(silent=True) or {}
    if config.USE_MOCK or not sf.is_configured():
        return jsonify({"ok": True})
    try:
        if request.method == "DELETE":
            repo.delete_application_parameter(payload.get("instanceName"), payload.get("parameterGroup"), payload.get("parameterKey"))
        else:
            repo.save_application_parameter(payload, create=request.method == "POST")
        return jsonify({"ok": True})
    except ValueError as exc:
        return _json_error(exc, 400)
    except Exception as exc:
        return _json_error(exc, 500)


@app.route("/api/events")
def events():
    # The browser opens this stream after /api/session has registered its stable
    # client ID. Avoid a new Snowflake identity lookup on every SSE reconnect.
    actor = _request_activity_actor(resolve=True)
    if not _identified_session(actor):
        return jsonify(ok=False, identityRequired=True, error='Resolve your Snowflake user before opening the event stream.'), 503
    client_metadata = {
        "clientId": str(request.args.get("clientId") or "")[:100],
        "page": str(request.args.get("page") or "Unknown page")[:100],
        "orchestrationSource": 'POSTGRES' if (config.POSTGRES_ENGINE_PRIMARY or request.args.get('orchestrationSource')=='POSTGRES') and os.getenv('KUMO_TASK_PROTOTYPE_ENABLED','').lower()=='true' and config.ENVIRONMENT in ('DEV','TST') else 'SNOWFLAKE',
        "ipAddress": _client_ip(),
        "userName": actor.get("userName") or "UNKNOWN",
        "displayName": actor.get("displayName") or actor.get("userName") or "Unknown user",
        "roleName": actor.get("roleName") or "Unknown role",
        "userAgent": _user_agent(),
    }
    response = Response(stream_with_context(realtime_broker.stream(client_metadata)), mimetype="text/event-stream")
    response.headers["Cache-Control"] = "no-cache"
    response.headers["X-Accel-Buffering"] = "no"
    response.headers["Connection"] = "keep-alive"
    return response


@app.route("/api/workflow-run-locks")
def workflow_run_locks():
    if config.USE_MOCK or not sf.is_configured():
        return jsonify({"ok": True, "locks": []})
    try:
        _reconcile_live_run_locks(monitor_cache.get())
        return jsonify({"ok": True, "locks": _live_run_lock_list(), "source": "live-memory+shared"})
    except Exception as exc:
        return _json_error(exc, 500)


@app.route("/api/realtime/state")
def realtime_state():
    return jsonify({
        "ok": True,
        **_build_info(),
        **_realtime_runtime_state(),
        "locks": _live_run_lock_list(),
        "events": _recent_run_event_list(),
        "generatedAt": _now_iso(),
    })


def _actor_context():
    if config.USE_MOCK or not sf.is_configured():
        return {
            "displayName": "Andreas Larsson",
            "userName": "ANDREAS",
            "roleName": "KUMO_ADMIN_ROLE",
            "callerRightsActive": False,
        }
    if sf.connection_mode() == "password":
        user_name = config.SNOWFLAKE_USER or "UNKNOWN"
        return {
            "displayName": os.getenv("KUMO_DISPLAY_NAME", "").strip() or user_name,
            "userName": user_name,
            "roleName": config.SNOWFLAKE_ROLE or "Unknown role",
            "warehouseName": config.SNOWFLAKE_WAREHOUSE or "Not selected",
            "mode": "password",
            "callerRightsActive": False,
            "callerTokenPresent": False,
        }
    try:
        actor = _cached_session_context()
        _register_active_user(actor, source="action")
        return actor
    except Exception as exc:
        app.logger.warning("Could not resolve actor context: %s", exc)
        return {
            "displayName": "KUMO user",
            "userName": "UNKNOWN",
            "roleName": "Unknown role",
            "callerRightsActive": sf.connection_mode() == "spcs-caller-oauth",
        }


app.extensions['orchestration_actor_context'] = _actor_context


@app.route("/api/workflows/<workflow_id>/run", methods=["POST"])
def run_workflow(workflow_id):
    return _run_workflow_impl(workflow_id, request.get_json(silent=True) or {}, "POST")


@app.route("/api/workflows/<workflow_id>/run-fallback")
def run_workflow_fallback(workflow_id):
    return _run_workflow_impl(workflow_id, {
        "triggerSource": request.args.get("triggerSource") or "MANUAL",
        "workflowName": request.args.get("workflowName") or "",
        "requestedBy": request.args.get("requestedBy") or "",
        "skipChildren": str(request.args.get("skipChildren") or "").lower() in ("1", "true", "yes"),
    }, "GET_FALLBACK")


def _complete_workflow_run_request(workflow_id, workflow_name, trigger_source, requested_by, actor, lock, requested_at, started_at, payload, client_ip, user_agent):
    with app.app_context():
        try:
            run_id = repo.request_run(
                workflow_id=workflow_id,
                trigger_source=trigger_source,
                requested_by=requested_by,
                skip_children=bool(payload.get("skipChildren", False)),
                dbt_command_override=payload.get("dbtCommandOverride"),
            )

            app.logger.info(
                "KUMO_RUN_TIMING workflow_id=%s step=queue_inserted run_id=%s elapsed_ms=%d",
                workflow_id,
                run_id,
                int((time.perf_counter() - started_at) * 1000),
            )

            queued_lock = None
            try:
                queued_lock = repo.mark_workflow_run_lock_queued(workflow_id, lock.get("lockId"), run_id)
            except Exception as exc:
                app.logger.warning("Could not mark shared run lock queued: %s", exc)

            current_lock = _upsert_live_run_lock({
                **(lock or {}),
                **(queued_lock or {}),
                "lockId": (queued_lock or {}).get("lockId") or lock.get("lockId") or f"live-{uuid.uuid4()}",
                "workflowId": workflow_id,
                "workflowName": workflow_name,
                "runId": run_id,
                "status": "QUEUED",
                "requestedBy": requested_by,
                "requestedByUser": actor.get("userName") or "",
                "requestedByRole": actor.get("roleName") or "",
                "requestedAt": (queued_lock or {}).get("requestedAt") or lock.get("requestedAt") or requested_at,
                "message": "Queued. Waiting for dispatcher pickup.",
            })

            queued_event = {
                "workflowId": workflow_id,
                "workflowName": workflow_name,
                "runId": run_id,
                "status": "QUEUED",
                "lock": current_lock,
                "actor": actor,
                "requestedBy": requested_by,
            }

            _publish_run_event("workflow_run_queued", queued_event)
            status_coordinator.track_run(workflow_id, workflow_name, run_id, actor, requested_by)

            if not queued_lock:
                try:
                    _persist_live_run_lock(
                        current_lock,
                        actor=actor,
                        client_ip=client_ip,
                        user_agent=user_agent,
                    )
                except Exception as exc:
                    app.logger.warning("Could not persist shared queued lock: %s", exc)
        except Exception as exc:
            _release_live_run_lock(workflow_id)
            try:
                repo.release_workflow_run_lock(
                    lock_id=(lock or {}).get("lockId"),
                    workflow_id=workflow_id,
                    status="FAILED",
                    reason="REQUEST_FAILED",
                    error_message=str(exc),
                )
            except Exception:
                pass

            failed_event = {
                "workflowId": workflow_id,
                "workflowName": workflow_name,
                "runId": (lock or {}).get("runId"),
                "status": "FAILED",
                "lock": lock,
                "actor": actor,
                "requestedBy": requested_by,
                "error": str(exc),
            }
            _publish_run_event("workflow_run_failed", failed_event)
            app.logger.warning("Could not complete workflow run request: %s", exc)


def _run_workflow_impl(workflow_id, payload, request_method):
    started_at = time.perf_counter()
    payload = payload or {}
    lock = None
    workflow_name = payload.get("workflowName") or workflow_id
    trigger_source = str(payload.get("triggerSource") or "MANUAL").upper()
    requested_at = _now_iso()
    actor = _actor_context()
    requested_by = (
        payload.get("requestedBy")
        or actor.get("displayName")
        or actor.get("userName")
        or "UNKNOWN"
    )

    if not config.USE_MOCK and sf.is_configured():
        existing_lock = _active_local_run_lock(workflow_id)
        if existing_lock:
            status = str(existing_lock.get("status") or "ACTIVE").upper()
            event_type = "workflow_run_queued" if status == "QUEUED" else "workflow_run_status"
            if status == "INITIATING":
                event_type = "workflow_run_requested"
            active_event = _publish_run_event(event_type, {
                "workflowId": workflow_id,
                "workflowName": existing_lock.get("workflowName") or workflow_name,
                "runId": existing_lock.get("runId") or "pending",
                "status": status,
                "lock": existing_lock,
                "requestedBy": existing_lock.get("requestedBy") or "",
            })
            return jsonify({
                "ok": False,
                "error": f"{workflow_name} is already {status}.",
                "status": status,
                "lock": existing_lock,
                "sequence": active_event.get("sequence"),
            }), 409

        lock = _upsert_live_run_lock({
            "lockId": f"request-{uuid.uuid4()}",
            "workflowId": workflow_id,
            "workflowName": workflow_name,
            "runId": "pending",
            "status": "INITIATING",
            "requestedBy": requested_by,
            "requestedByUser": actor.get("userName") or "",
            "requestedByRole": actor.get("roleName") or "",
            "requestedAt": requested_at,
            "message": "Initiating. Validating request.",
        })
        _publish_run_event("workflow_run_requested", {
            "workflowId": workflow_id,
            "workflowName": workflow_name,
            "runId": "pending",
            "status": "INITIATING",
            "lock": lock,
            "actor": actor,
            "requestedBy": requested_by,
            "requestedAt": requested_at,
        })

    app.logger.info(
        "KUMO_ACTION action=run_workflow method=%s workflow_id=%s actor=%s user=%s role=%s caller_rights=%s",
        request_method,
        workflow_id,
        actor.get("displayName"),
        actor.get("userName"),
        actor.get("roleName"),
        actor.get("callerRightsActive"),
    )

    if config.USE_MOCK or not sf.is_configured():
        response = {
            "ok": True,
            "runId": "mock-run",
            "status": "QUEUED",
            "actor": actor,
            "message": "Mock mode: run request accepted",
        }
        _record_interaction(
            "RUN_WORKFLOW",
            actor=actor,
            entity_type="WORKFLOW",
            entity_id=workflow_id,
            workflow_id=workflow_id,
            run_id="mock-run",
            payload=payload,
            response=response,
        )
        return jsonify(response)

    try:
        durable_lock = repo.acquire_workflow_run_lock(
            workflow_id,
            workflow_name=workflow_name,
            actor=actor,
            client_ip=_client_ip(),
            user_agent=_user_agent(),
        )
        lock = _upsert_live_run_lock({
            **(lock or {}),
            **(durable_lock or {}),
            "workflowId": workflow_id,
            "workflowName": workflow_name,
            "status": "INITIATING",
            "requestedBy": requested_by,
            "requestedByUser": actor.get("userName") or "",
            "requestedByRole": actor.get("roleName") or "",
            "requestedAt": (durable_lock or {}).get("requestedAt") or (lock or {}).get("requestedAt") or requested_at,
            "message": "Initiating. Waiting for Snowflake queue insert.",
        })

        requested_event = {
            "workflowId": workflow_id,
            "workflowName": workflow_name,
            "runId": lock.get("runId") or "pending",
            "status": "INITIATING",
            "lock": lock,
            "actor": actor,
            "requestedBy": requested_by,
            "requestedAt": lock.get("requestedAt") or requested_at,
        }

        requested_event = _publish_run_event("workflow_run_requested", requested_event)

        app.logger.info(
            "KUMO_RUN_TIMING workflow_id=%s step=run_requested_broadcast elapsed_ms=%d",
            workflow_id,
            int((time.perf_counter() - started_at) * 1000),
        )

        client_ip = _client_ip()
        user_agent = _user_agent()
        Thread(
            target=_complete_workflow_run_request,
            name=f"kumo-run-request-{str(workflow_id)[:8]}",
            daemon=True,
            args=(workflow_id, workflow_name, trigger_source, requested_by, actor, lock, requested_at, started_at, payload, client_ip, user_agent),
        ).start()

        # Do not force a full monitor refresh here.
        # It is slower and may briefly return the previous persisted status before
        # the dispatcher/history has caught up. Server-sent events plus the
        # run-lock overlay give all open browsers the immediate cross-user status instead.
        response = {
            "ok": True,
            "runId": lock.get("runId") or "pending",
            "status": "INITIATING",
            "lock": lock,
            "actor": actor,
            "sequence": requested_event.get("sequence"),
        }

        _record_interaction(
            "RUN_WORKFLOW",
            actor=actor,
            entity_type="WORKFLOW",
            entity_id=workflow_id,
            workflow_id=workflow_id,
            run_id=lock.get("runId") or "pending",
            payload=payload,
            response=response,
        )
        return jsonify(response)

    except repo.WorkflowAlreadyActive as exc:
        current_lock = exc.lock or {}
        if current_lock.get("workflowId"):
            _release_live_run_lock(workflow_id)
            _upsert_live_run_lock(current_lock)
            status = str(current_lock.get("status") or "ACTIVE").upper()
            event_type = "workflow_run_queued" if status == "QUEUED" else "workflow_run_status"
            if status == "INITIATING":
                event_type = "workflow_run_requested"
            active_event = {
                "workflowId": workflow_id,
                "workflowName": current_lock.get("workflowName") or workflow_name,
                "runId": current_lock.get("runId") or "pending",
                "status": status,
                "lock": current_lock,
                "actor": actor,
                "requestedBy": current_lock.get("requestedBy") or "",
            }
            _publish_run_event(event_type, active_event)
        _record_interaction(
            "RUN_WORKFLOW",
            actor=actor,
            entity_type="WORKFLOW",
            entity_id=workflow_id,
            workflow_id=workflow_id,
            status="ACTIVE",
            success=False,
            error_message=str(exc),
            payload=payload,
        )
        return jsonify({
            "ok": False,
            "error": str(exc),
            "status": current_lock.get("status") or "ACTIVE",
            "lock": current_lock,
            "actor": actor,
        }), 409

    except Exception as exc:
        _release_live_run_lock(workflow_id)

        try:
            repo.release_workflow_run_lock(
                lock_id=(lock or {}).get("lockId"),
                workflow_id=workflow_id,
                status="FAILED",
                reason="REQUEST_FAILED",
                error_message=str(exc),
            )
        except Exception:
            pass

        _publish_run_event("workflow_run_failed", {
            "workflowId": workflow_id,
            "workflowName": workflow_name,
            "runId": (lock or {}).get("runId"),
            "status": "FAILED",
            "lock": lock,
            "actor": actor,
            "requestedBy": requested_by,
            "error": str(exc),
        })

        _record_interaction(
            "RUN_WORKFLOW",
            actor=actor,
            entity_type="WORKFLOW",
            entity_id=workflow_id,
            workflow_id=workflow_id,
            status="FAILED",
            success=False,
            error_message=str(exc),
            payload=payload,
        )
        return _json_error(exc, 500)


@app.route("/api/workflows/<workflow_id>")
def workflow_detail(workflow_id):
    if config.USE_MOCK or not sf.is_configured():
        workflow = next((w for w in MOCK_MONITOR["workflows"] if w["workflowId"] == workflow_id), None)
        if not workflow:
            return _json_error("Workflow not found", 404)
        return jsonify({
            "ok": True,
            "workflowId": workflow_id,
            "workflowName": workflow["workflowName"],
            "workflowGroup": workflow["workflowGroup"],
            "workflowType": workflow["workflowType"],
            "workflowEnabled": workflow["workflowEnabled"],
            "description": "Mock workflow",
            "dbtCommand": "dbt build --select tag:daily" if workflow["workflowType"] == "DBT" else "",
            "sqlCommand": "select 1" if workflow["workflowType"] == "SQL" else "",
            "dbtProjectFqn": DBT_PROJECT_TEMPLATE,
            "dbtTarget": DBT_TARGET_TEMPLATE,
            "scheduleCron": workflow["scheduleCron"],
            "scheduleTimezone": workflow["scheduleTimezone"],
            "taskEnabled": workflow["taskEnabled"],
            "onSuccess": [],
            "onFail": [],
            "notifications": {"onSuccessEmail": False, "onFailEmail": True, "successGroup": "", "failGroup": "Ops", "emailIntegration": "MY_EMAIL_INT", "environment": "PROD"},
            "workflowOptions": [{"workflowId": w["workflowId"], "label": f"{w['workflowGroup']} / {w['workflowName']}"} for w in MOCK_MONITOR["workflows"] if w["workflowId"] != workflow_id],
            "emailGroups": ["Ops", "Data Platform"],
        })
    # Keep this endpoint fast. It is used only to populate the Edit modal.
    # Do not resolve actor context or write audit rows here; those extra Snowflake
    # connections made the modal take 15-25 seconds. Save/clone/delete/toggle/run
    # actions are still audited.
    try:
        result = {"ok": True, **repo.get_workflow_detail(workflow_id)}
        return jsonify(result)
    except Exception as exc:
        return _json_error(exc, 404)


@app.route("/api/workflows/<workflow_id>", methods=["PATCH"])
def update_workflow(workflow_id):
    payload = request.get_json(silent=True) or {}
    actor = _actor_context()
    if config.USE_MOCK or not sf.is_configured():
        response = {"ok": True, "workflowId": workflow_id, "message": "Mock mode: workflow update accepted"}
        _record_interaction("UPDATE_WORKFLOW", actor=actor, entity_type="WORKFLOW", entity_id=workflow_id, workflow_id=workflow_id, payload=payload, response=response)
        return jsonify(response)
    try:
        result = repo.update_workflow_detail(workflow_id, payload)
        monitor_cache.refresh_async()
        response = {"ok": True, "workflow": result}
        _record_interaction("UPDATE_WORKFLOW", actor=actor, entity_type="WORKFLOW", entity_id=workflow_id, workflow_id=workflow_id, payload=payload, response={"ok": True})
        return jsonify(response)
    except Exception as exc:
        _record_interaction("UPDATE_WORKFLOW", actor=actor, entity_type="WORKFLOW", entity_id=workflow_id, workflow_id=workflow_id, status="FAILED", success=False, error_message=str(exc), payload=payload)
        return _json_error(exc, 500)


@app.route("/api/workflows/<workflow_id>/clone", methods=["POST"])
def clone_workflow(workflow_id):
    actor = _actor_context()
    if config.USE_MOCK or not sf.is_configured():
        response = {"ok": True, "workflowId": "mock-clone", "message": "Mock mode: clone accepted"}
        _record_interaction("CLONE_WORKFLOW", actor=actor, entity_type="WORKFLOW", entity_id=workflow_id, workflow_id=workflow_id, response=response)
        return jsonify(response)
    try:
        result = repo.clone_workflow(workflow_id)
        monitor_cache.refresh_async()
        response = {"ok": True, "workflow": result}
        _record_interaction("CLONE_WORKFLOW", actor=actor, entity_type="WORKFLOW", entity_id=workflow_id, workflow_id=workflow_id, response={"ok": True, "newWorkflow": result})
        return jsonify(response)
    except Exception as exc:
        _record_interaction("CLONE_WORKFLOW", actor=actor, entity_type="WORKFLOW", entity_id=workflow_id, workflow_id=workflow_id, status="FAILED", success=False, error_message=str(exc))
        return _json_error(exc, 500)


@app.route("/api/workflows/<workflow_id>", methods=["DELETE"])
def delete_workflow(workflow_id):
    actor = _actor_context()
    if config.USE_MOCK or not sf.is_configured():
        response = {"ok": True, "workflowId": workflow_id, "message": "Mock mode: delete accepted"}
        _record_interaction("DELETE_WORKFLOW", actor=actor, entity_type="WORKFLOW", entity_id=workflow_id, workflow_id=workflow_id, response=response)
        return jsonify(response)
    try:
        result = repo.delete_workflow(workflow_id)
        monitor_cache.refresh_async()
        response = {"ok": True, **result}
        _record_interaction("DELETE_WORKFLOW", actor=actor, entity_type="WORKFLOW", entity_id=workflow_id, workflow_id=workflow_id, response=response)
        return jsonify(response)
    except Exception as exc:
        _record_interaction("DELETE_WORKFLOW", actor=actor, entity_type="WORKFLOW", entity_id=workflow_id, workflow_id=workflow_id, status="FAILED", success=False, error_message=str(exc))
        return _json_error(exc, 500)


@app.route("/api/workflows/<workflow_id>/workflow-enabled", methods=["POST"])
def workflow_enabled(workflow_id):
    payload = request.get_json(silent=True) or {}
    enabled = bool(payload.get("enabled"))
    actor = _actor_context()
    if config.USE_MOCK or not sf.is_configured():
        response = {"ok": True, "workflowId": workflow_id, "workflowEnabled": enabled}
        _record_interaction("TOGGLE_WORKFLOW", actor=actor, entity_type="WORKFLOW", entity_id=workflow_id, workflow_id=workflow_id, payload=payload, response=response)
        return jsonify(response)
    try:
        result = repo.toggle_workflow(workflow_id, enabled)
        monitor_cache.refresh_async()
        response = {"ok": True, **result}
        _record_interaction("TOGGLE_WORKFLOW", actor=actor, entity_type="WORKFLOW", entity_id=workflow_id, workflow_id=workflow_id, payload=payload, response=response)
        return jsonify(response)
    except Exception as exc:
        _record_interaction("TOGGLE_WORKFLOW", actor=actor, entity_type="WORKFLOW", entity_id=workflow_id, workflow_id=workflow_id, status="FAILED", success=False, error_message=str(exc), payload=payload)
        return _json_error(exc, 500)


@app.route("/api/workflows/<workflow_id>/schedule-enabled", methods=["POST"])
def schedule_enabled(workflow_id):
    payload = request.get_json(silent=True) or {}
    enabled = bool(payload.get("enabled"))
    actor = _actor_context()
    if config.USE_MOCK or not sf.is_configured():
        response = {"ok": True, "workflowId": workflow_id, "taskEnabled": enabled}
        _record_interaction("TOGGLE_SCHEDULE", actor=actor, entity_type="WORKFLOW", entity_id=workflow_id, workflow_id=workflow_id, payload=payload, response=response)
        return jsonify(response)
    try:
        result = repo.toggle_schedule(workflow_id, enabled)
        monitor_cache.refresh_async()
        response = {"ok": True, **result}
        _record_interaction("TOGGLE_SCHEDULE", actor=actor, entity_type="WORKFLOW", entity_id=workflow_id, workflow_id=workflow_id, payload=payload, response=response)
        return jsonify(response)
    except Exception as exc:
        _record_interaction("TOGGLE_SCHEDULE", actor=actor, entity_type="WORKFLOW", entity_id=workflow_id, workflow_id=workflow_id, status="FAILED", success=False, error_message=str(exc), payload=payload)
        return _json_error(exc, 500)


@app.route("/api/workflows/<workflow_id>/history")
def workflow_history(workflow_id):
    limit = request.args.get("limit", "100")
    if config.USE_MOCK or not sf.is_configured():
        return jsonify({"ok": True, "source": "mock", "rows": [r for r in MOCK_HISTORY if r.get("WORKFLOW_ID") == workflow_id]})
    actor = _actor_context()
    try:
        with sf.connection_scope(use_warehouse=True, include_context=True, force_service=True):
            rows = repo.load_workflow_history(workflow_id, limit)
            _record_interaction("VIEW_WORKFLOW_HISTORY", actor=actor, entity_type="WORKFLOW", entity_id=workflow_id, workflow_id=workflow_id, payload={"limit": limit}, response={"rowCount": len(rows)})
        return jsonify({"ok": True, "source": "snowflake", "rows": rows})
    except Exception as exc:
        _record_interaction("VIEW_WORKFLOW_HISTORY", actor=actor, entity_type="WORKFLOW", entity_id=workflow_id, workflow_id=workflow_id, status="FAILED", success=False, error_message=str(exc), payload={"limit": limit})
        return _json_error(exc, 500)


@app.route("/api/workflows/<workflow_id>/dag")
def workflow_dag(workflow_id):
    if config.USE_MOCK or not sf.is_configured():
        workflow = next((item for item in MOCK_MONITOR["workflows"] if item["workflowId"] == workflow_id), {})
        return jsonify({"ok": True, "dbtCommand": workflow.get("dbtCommand", "dbt build --select tag:daily"), "run": {"RUN_ID": "mock-run", "STATUS": "RUNNING"}, "nodes": [], "edges": [], "errors": []})
    actor = _actor_context()
    try:
        # The DAG data and its audit records are all application-owned, so reuse
        # one service-context Snowflake connection for the complete request.
        with sf.connection_scope(use_warehouse=True, include_context=True, force_service=True):
            result = repo.load_dag_run(workflow_id, request.args.get("runId"))
            _record_interaction("VIEW_DAG_RUN", actor=actor, entity_type="WORKFLOW", entity_id=workflow_id, workflow_id=workflow_id, response={"ok": True})
        return jsonify({"ok": True, **result})
    except Exception as exc:
        _record_interaction("VIEW_DAG_RUN", actor=actor, entity_type="WORKFLOW", entity_id=workflow_id, workflow_id=workflow_id, status="FAILED", success=False, error_message=str(exc))
        return _json_error(exc, 500)


@app.route("/api/workflow-command-preview", methods=["POST"])
def workflow_command_preview():
    definition = request.get_json(silent=True) or {}
    try:
        validate_definition(definition)
        if config.USE_MOCK or not sf.is_configured():
            return _json_error("Command preview requires the configured environment's Snowflake connection.", 400)
        with sf.connection_scope(use_warehouse=True, include_context=True, force_service=True):
            result = repo.resolve_workflow_command(definition)
        return jsonify(result)
    except ValueError as exc:
        return _json_error(exc, 400)
    except Exception as exc:
        app.logger.exception("Failed to resolve workflow command")
        return _json_error(exc, 500)


@app.route("/api/workflows/<workflow_id>/dag-preview", methods=["POST"])
def workflow_dag_preview(workflow_id):
    payload = request.get_json(silent=True) or {}
    if config.USE_MOCK or not sf.is_configured():
        return jsonify({
            "ok": True,
            "source": "mock",
            "workflowId": workflow_id,
            "selection": ["models/example"],
            "nodes": [
                {"id": "model.mock.source", "label": "SOURCE", "path": "models/example/source.sql", "materialization": "view", "tests": 0},
                {"id": "model.mock.target", "label": "TARGET", "path": "models/example/target.sql", "materialization": "table", "tests": 1},
            ],
            "edges": [{"source": "model.mock.source", "target": "model.mock.target"}],
            "modelCount": 2,
            "testCount": 1,
        })
    try:
        # Preview executes dbt list only. It deliberately bypasses the dispatcher,
        # workflow history, MODEL_PROGRESS, TEST_PROGRESS and RUN_LOG.
        result = repo.load_dag_preview(workflow_id, payload.get("dbtCommand"))
        return jsonify({"ok": True, "source": "snowflake", **result})
    except Exception as exc:
        app.logger.exception("Failed to preview DBT DAG")
        return _json_error(exc, 500)


@app.route("/api/history")
def history():
    limit = request.args.get("limit", "200")
    if config.USE_MOCK or not sf.is_configured():
        return jsonify({"ok": True, "source": "mock", "rows": MOCK_HISTORY})
    try:
        with sf.connection_scope(use_warehouse=True, include_context=True, force_service=True):
            rows = repo.load_history(limit)
        return jsonify({"ok": True, "source": "snowflake", "rows": rows})
    except Exception as exc:
        app.logger.exception("Failed to load history")
        return jsonify({"ok": False, "source": "error", "error": str(exc), "rows": []}), 500


@app.route("/api/executions/<run_id>/log")
def execution_log(run_id):
    workflow_id = request.args.get("workflowId") or None
    if config.USE_MOCK or not sf.is_configured():
        history_row = next((row for row in MOCK_HISTORY if str(row.get("RUN_ID")) == str(run_id)), None)
        return jsonify({
            "ok": True,
            "source": "mock",
            "runId": run_id,
            "history": history_row,
            "modelProgress": [],
            "testProgress": [],
            "runLog": [],
            "warnings": {},
        })
    actor = _actor_context()
    try:
        with sf.connection_scope(use_warehouse=True, include_context=True, force_service=True):
            result = repo.load_execution_log(run_id, workflow_id)
            _record_interaction("VIEW_EXECUTION_LOG", actor=actor, entity_type="RUN", entity_id=run_id, workflow_id=workflow_id, response={"ok": True})
        return jsonify({"ok": True, "source": "snowflake", **result})
    except Exception as exc:
        _record_interaction("VIEW_EXECUTION_LOG", actor=actor, entity_type="RUN", entity_id=run_id, workflow_id=workflow_id, status="FAILED", success=False, error_message=str(exc))
        return _json_error(exc, 500)


@app.route("/api/notifications")
def notifications():
    if config.USE_MOCK or not sf.is_configured():
        return jsonify({"source": "mock", "rows": []})
    try:
        rows = sf.query_service(f"SELECT * FROM {config.T_NOTIFICATIONS} ORDER BY WORKFLOW_ID", use_warehouse=True, include_context=True)
        from utils import normalize_rows
        return jsonify({"ok": True, "source": "snowflake", "rows": normalize_rows(rows)})
    except Exception as exc:
        return jsonify({"source": "error", "error": str(exc), "rows": []}), 200


@app.route("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/sfc_oauth_complete")
@app.route("/sfc-oauth-complete")
@app.route("/sfc_oatch_complete")
@app.route("/sfc-oatch-complete")
def snowflake_oauth_complete():
    app.logger.info("Snowflake OAuth callback path reached app: %s", request.path)
    return send_from_directory(app.static_folder, "index.html")


@app.errorhandler(Exception)
def handle_unexpected_error(error):
    if isinstance(error, HTTPException):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": error.description, "type": error.__class__.__name__}), error.code
        return error

    app.logger.exception("Unhandled application error")
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": str(error), "type": error.__class__.__name__}), 500
    return jsonify({"ok": False, "error": str(error), "type": error.__class__.__name__}), 500


@app.errorhandler(404)
def not_found(error):
    if request.path.startswith("/api/"):
        return jsonify({"ok": False, "error": "API route not found", "path": request.path}), 404
    return send_from_directory(app.static_folder, "index.html")


register_task_prototype(app, _action_actor_context, log_setup=_ensure_environment)
