import ErrorNotice from './ErrorNotice.jsx'
import { useCallback, useState } from 'react'
import { api } from '../api.js'
import { LogTable, ValueViewer } from '../pages/ExecutionLog.jsx'
import { useRead } from './ExecutionPlanDialog.jsx'
import LoadingState from './LoadingState.jsx'
import StatusBadge from './StatusBadge.jsx'

const activeLog = data => ['WAITING', 'PENDING', 'SUBMITTING', 'INITIATING', 'QUEUED', 'CLAIMED', 'RUNNING'].includes(data.history?.STATUS)

function TaskLog({ workflowId, source, task }) {
  const [detail, setDetail] = useState(null)
  const jobId = String(task.row.jobId)
  const type = task.definition?.JOB_TYPE || task.live?.JOB_TYPE
  const run = task.live?.run
  // A plan request identifies the workflow run, even when a retained job points
  // to an older execution. Keep that request selected after the plan finishes.
  const runId = task.request ? task.request.requestRunId || task.request.runId
    : (run?.selected !== false && run?.runId) || task.live?.lastRun?.runId || task.live?.lastResult?.runId
  const hasRequest = Boolean(task.request)
  const load = useCallback(async () => {
    let selectedRunId = runId
    if (!selectedRunId && !hasRequest) {
      const history = await api.orchestrationHistory({ workflowId, jobId, days: 0, limit: 1 }, false, source)
      selectedRunId = history.runs?.[0]?.runId
    }
    if (!selectedRunId) return { runId: null }
    return source === 'POSTGRES' ? api.postgresLog(workflowId, selectedRunId, jobId, type !== 'SQL')
      : api.orchestrationLog(workflowId, selectedRunId, jobId)
  }, [workflowId, source, jobId, runId, hasRequest, type])
  const log = useRead(load, 5000, activeLog)
  const data = log.data
  const isDbt = String(type || data?.history?.WORKFLOW_TYPE || '').toUpperCase() === 'DBT'
  const message = data?.history?.ERROR_MESSAGE || data?.history?.PAYLOAD_MESSAGE
  return <>
    <div className="dependency-log-summary">
      {data?.history && <StatusBadge status={data.history.STATUS} />}
      {data?.runId && <span>Run ID <code>{data.runId}</code></span>}
      <button type="button" className="button" disabled={log.loading} onClick={log.refresh}>Refresh log</button>
    </div>
    <ErrorNotice message={log.error}></ErrorNotice>
    {log.loading && !data && <LoadingState>Loading execution log…</LoadingState>}
    {data && (!data.runId ? <p className="dependency-detail-empty">{hasRequest ? 'No execution has started for this task yet.' : 'No execution log for this job yet.'}</p>
      : isDbt ? <>
        {data.snowflakeLogs?.shared && <p className="dependency-log-notice">Event log rows are shared by jobs in this workflow execution and may include other jobs.</p>}
        {data.warnings?.runLog && <div className="alert warning" role="alert">Event log is unavailable: {data.warnings.runLog}</div>}
        <LogTable rows={data.runLog || []} sourceKey="runLog" hiddenColumns={['JOB_NAME']} onViewValue={setDetail} />
      </> : <div className="dependency-log-message"><h4>Workflow history message</h4><p>{message || 'No message recorded in workflow history.'}</p></div>)}
    <ValueViewer detail={detail} onClose={() => setDetail(null)} />
  </>
}

export default function DependencyExecutionLog({ workflowId, source, task }) {
  if (!task) return <p className="dependency-detail-empty">No jobs assigned to this workflow.</p>
  return <section className="dependency-execution-log" aria-label="Job execution log">
    <h4>Execution log</h4>
    <TaskLog key={`${workflowId}:${task.key}`} workflowId={workflowId} source={source} task={task} />
  </section>
}
