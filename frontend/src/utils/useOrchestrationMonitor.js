import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '../api.js'

export const activeWorkflowStatuses = new Set(['SUBMITTING', 'INITIATING', 'QUEUED', 'CLAIMED', 'RUNNING', 'UNKNOWN'])

export function applySubmission(workflow, submissions = []) {
  const submission = submissions.find(row => row.workflowId === workflow.WORKFLOW_ID && activeWorkflowStatuses.has(row.status))
  // A durable execution always wins, even before the asynchronous receipt has
  // learned its run ID. A late receipt must never hide RUNNING or SUCCESS.
  if (!submission || workflow.run.requestId === submission.requestId ||
      (submission.runId && workflow.run.runId === submission.runId) ||
      workflow.requests?.some(request => request.requestId === submission.requestId)) return workflow
  if (workflow.source === 'POSTGRES') return { ...workflow, canRun: false, runUnavailable: 'Workflow is being prepared.',
    requests: [...(workflow.requests || []), { runId: submission.runId || submission.requestId, requestId: submission.requestId,
      status: 'QUEUED', planStatus: 'QUEUED', requestedAt: submission.submittedAt, requestedBy: submission.requestedBy,
      trigger: { kind: 'MANUAL' }, waitingFor: [], jobs: (workflow.jobs || []).filter(job => !job.runOnly).map(job => ({
        jobId: job.JOB_ID, type: job.JOB_TYPE, source: 'POSTGRES', status: job.JOB_IS_ENABLED === false ? 'SKIPPED' : 'PENDING' })) }],
    planning: ['RUNNING', 'NEEDS REVIEW', 'CANCELLING'].includes(workflow.planning?.status) ? workflow.planning : { ...workflow.planning, status: submission.status === 'QUEUED' ? 'QUEUED' : 'INITIATING',
      requestId: submission.requestId, requestedAt: submission.submittedAt, waitingFor: [], message: 'Workflow is being prepared.' } }
  const jobIndex = workflow.jobs.findIndex(job => job.JOB_ID === submission.jobId)
  let first = true
  return { ...workflow, canRun: false, runUnavailable: 'Workflow is being prepared.',
    run: { status: submission.status === 'QUEUED' ? 'QUEUED' : 'INITIATING',
      jobExecutionMode: workflow.JOB_EXECUTION_MODE || 'SEQUENTIAL',
      runId: submission.runId, requestedAt: submission.submittedAt,
      requestId: submission.requestId, mode: submission.mode, requestedBy: submission.requestedBy, queryId: submission.queryId },
    progress: { total: workflow.jobs.length, succeeded: 0, failed: 0, skipped: 0, percent: 0 },
    jobs: workflow.jobs.map((job, index) => {
      const selected = !job.runOnly && job.JOB_IS_ENABLED !== false &&
        (submission.mode === 'WORKFLOW' || (submission.mode === 'JOB_ONLY' ? index === jobIndex : index >= jobIndex))
      const status = selected ? first || workflow.JOB_EXECUTION_MODE === 'PARALLEL' ? 'INITIATING' : 'PENDING' : 'SKIPPED'
      if (selected) first = false
      return { ...job, run: { status, message: selected ? '' : 'Not selected for this execution' }, progress: null }
    }) }
}

export default function useOrchestrationMonitor(enabled = true, source = 'SNOWFLAKE') {
  const [data, setData] = useState(null)
  const [error, setError] = useState('')
  const [refreshing, setRefreshing] = useState(false)
  const [unavailable, setUnavailable] = useState(false)
  const requestRefresh = useRef(null)
  const latest = useRef(null)
  useEffect(() => { setData(null); latest.current = null; setError(''); setUnavailable(false) }, [source])
  const refresh = useCallback(() => requestRefresh.current?.(), [])
  useEffect(() => {
    if (!enabled) return undefined
    let active = true, fetching = false, lastUpdate = 0, failures = 0, retryAt = 0, received = 0, timer
    let requestVersion = 0, manualFetching = false
    const interval = source === 'POSTGRES' ? 2000 : 15000
    const visible = () => document.visibilityState !== 'hidden' && navigator.onLine !== false
    function schedule() {
      window.clearTimeout(timer)
      if (active && visible()) timer = window.setTimeout(tick, retryAt ? Math.max(0, retryAt - Date.now()) : interval)
    }
    function failed(failure) {
      failures++; retryAt = Date.now() + 3000
      setUnavailable(true)
      if (failures > 5) setError(failure.message)
    }
    function receive(next) {
      if (!active) return
      if (next?.error || next?.ok === false) throw new Error(next.error || 'Live run status is unavailable')
      failures = 0; retryAt = 0; received++
      setError(''); setUnavailable(false)
      if (latest.current?.cacheId && latest.current.cacheId === next.cacheId && latest.current.revision > next.revision) return
      latest.current = next
      setData(next)
    }
    async function snapshot(force = false, initial = false) {
      if (!active || (fetching && (!force || manualFetching)) || navigator.onLine === false || (!initial && !visible())) return
      if (!force && Date.now() < retryAt) { schedule(); return }
      window.clearTimeout(timer)
      // An explicit refresh may supersede a slow poll. Its late response must
      // never restore an old status or error; repeated manual clicks coalesce.
      fetching = true; manualFetching = force
      const version = ++requestVersion
      setRefreshing(true)
      const before = received
      try {
        const next = await (source === 'POSTGRES' ? api.postgresMonitor() : api.orchestrationMonitor(force))
        if (version === requestVersion) receive(next)
      }
      catch (failure) { if (active && version === requestVersion && received === before) failed(failure) }
      finally {
        if (active && version === requestVersion) { fetching = false; manualFetching = false; setRefreshing(false); schedule() }
      }
    }
    function tick() {
      // Fallback reads use the shared snapshot; only an explicit user refresh
      // asks Snowflake to refresh it. Recovery retries are three seconds apart.
      if (source === 'POSTGRES' || failures || Date.now() - lastUpdate > 20000) snapshot()
      else schedule()
    }
    function realtime(event) {
      const message = event.detail
      if (source !== 'POSTGRES' && message?.type === 'orchestration_update') {
        try { receive(message.data); lastUpdate = Date.now() }
        catch (failure) { if (Date.now() >= retryAt) failed(failure) }
        schedule()
      }
      if (message?.type === 'connected') snapshot()
    }
    function resume() { window.clearTimeout(timer); if (visible()) snapshot() }
    requestRefresh.current = () => snapshot(true)
    window.addEventListener('kumo:realtime', realtime)
    window.addEventListener('online', resume)
    window.addEventListener('offline', resume)
    document.addEventListener('visibilitychange', resume)
    // Hidden tabs may load once so their initial page still opens normally.
    snapshot(false, true)
    return () => {
      active = false; window.clearTimeout(timer); requestRefresh.current = null
      window.removeEventListener('kumo:realtime', realtime)
      window.removeEventListener('online', resume); window.removeEventListener('offline', resume)
      document.removeEventListener('visibilitychange', resume)
    }
  }, [enabled, source])
  const acceptSubmission = useCallback(receipt => setData(previous => {
    if (!previous || previous.rows.some(row => row.WORKFLOW_ID === receipt.workflowId && row.run.requestId === receipt.requestId)) return previous
    const existing = previous.submissions?.find(row => row.requestId === receipt.requestId)
    return { ...previous, submissions: [...(previous.submissions || []).filter(row => row.requestId !== receipt.requestId), { ...existing, ...receipt }] }
  }), [])
  return { data, error, unavailable, loading: !error && (!data || data.warming), refreshing, refresh, acceptSubmission }
}
