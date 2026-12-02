-- TST app promotion; only the app image and digest change.
USE ROLE KUMO_ADMIN;
ALTER SERVICE KUMO_TST.MONITOR_APP.KUMO_MONITOR_SERVICE FROM SPECIFICATION $$
{
  "spec": {
    "containers": [
      {
        "name": "monitor",
        "image": "vymkbmw-ov24823.registry.snowflakecomputing.com/kumo_shared/monitor_app/monitor_repository/kumo-monitor:build-246-1-978345b5ef55",
        "sha256": "@sha256:71cc8c43f37b366d26af60a0db029f6d6b3528519a4c67ba31e8a90ef33914b8",
        "env": {
          "KUMO_ENVIRONMENT_TABLE": "KUMO_TST.MONITOR_META.APPLICATION_PARAMETERS",
          "KUMO_ENV": "TST",
          "KUMO_DEPLOYMENT_ENV": "TEST",
          "SNOWFLAKE_WAREHOUSE": "KUMO_ELT_GEN_1",
          "KUMO_TASK_WAREHOUSE": "KUMO_ELT_GEN_1",
          "KUMO_LIM_ROLE": "KUMO_ADMIN",
          "KUMO_AUTO_RESUME_TASKS": "false",
          "SNOWFLAKE_STATEMENT_TIMEOUT_SECONDS": "7200",
          "SNOWFLAKE_NETWORK_TIMEOUT_SECONDS": "7200",
          "KUMO_ORCHESTRATION_RUNS_ENABLED": "true",
          "KUMO_TASK_PROTOTYPE_ENABLED": "true",
          "KUMO_POSTGRES_ENGINE_PRIMARY": "true",
          "KUMO_TASK_ENGINE_RUNTIME_ENABLED": "true",
          "KUMO_PG_BUSINESS_JOBS_ENABLED": "true",
          "KUMO_TASK_ENGINE_WORKER_ENABLED": "true",
          "KUMO_PG_NOTIFICATIONS_ENABLED": "true",
          "KUMO_POSTGRES_HOST": "kumo-monitor-postgres-service.my3v.svc.spcs.internal",
          "KUMO_POSTGRES_DATABASE": "kumo_engine_tst",
          "KUMO_PG_TASK_NAMESPACE": "KUMO_TST.MONITOR_APP",
          "KUMO_PG_TASK_ROLE": "KUMO_ADMIN",
          "KUMO_PG_TASK_WAREHOUSE": "KUMO_ELT_GEN_1"
        },
        "readinessProbe": {
          "port": 5000,
          "path": "/api/orchestration/task-engine/ready"
        },
        "resources": {
          "limits": {
            "memory": "6Gi",
            "cpu": "1"
          },
          "requests": {
            "memory": "0.5Gi",
            "cpu": "0.25"
          }
        },
        "secrets": [
          {
            "snowflakeSecret": {
              "objectName": "KUMO_TST.MONITOR_APP.KUMO_MONITOR_POSTGRES_CREDENTIALS"
            },
            "secretKeyRef": "username",
            "envVarName": "KUMO_POSTGRES_USER"
          },
          {
            "snowflakeSecret": {
              "objectName": "KUMO_TST.MONITOR_APP.KUMO_MONITOR_POSTGRES_CREDENTIALS"
            },
            "secretKeyRef": "password",
            "envVarName": "KUMO_POSTGRES_PASSWORD"
          }
        ]
      }
    ],
    "endpoints": [
      {
        "name": "kumo-monitor-tst-ui",
        "port": 5000,
        "public": true
      }
    ]
  },
  "capabilities": {
    "securityContext": {
      "executeAsCaller": true
    }
  }
}
$$;
