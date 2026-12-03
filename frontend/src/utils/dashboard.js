import { planRequests, requestStatus, requestProgress } from './monitorActivity.js'

// Keep latest completed outcomes separate from requests in currently active plans.
export function dashboardOverview(snapshot = {}, engineHealth = null) {
  const postgres = snapshot.source === 'POSTGRES'
  const active = new Set(['SUBMITTING', 'INITIATING', 'UNKNOWN', 'QUEUED', 'CLAIMED', 'RUNNING'])
  const workflows = (snapshot.rows || []).filter(w => !w.isUnassigned).map(workflow => {
    const submission = (snapshot.submissions || []).find(item => item.workflowId === workflow.WORKFLOW_ID && active.has(item.status))
    const pending = submission && (!submission.runId || submission.runId !== workflow.run?.runId)
    const run = postgres ? workflow.lastResult || { status: 'NO RESULT' }
      : pending ? { status: 'INITIATING', requestedAt: submission.submittedAt } : workflow.run || {}
    const requests = postgres ? planRequests(workflow).map(request => ({ ...request,
      displayStatus: requestStatus(request), progress: requestProgress(request) }))
      : active.has(run.status) ? [{ ...run, displayStatus: requestStatus(run), progress: { ...workflow.progress, finished: workflow.progress?.completed || 0 } }] : []
    return {
      workflowId: workflow.WORKFLOW_ID, workflowName: workflow.WORKFLOW_NAME,
      workflowGroup: workflow.WORKFLOW_GROUP, lastStatus: run.status === 'CLAIMED' ? 'INITIATING' : run.status || 'NO RESULT', lastRunId: run.runId,
      lastStartTime: run.start || run.requestedAt, lastEndTime: run.end,
      jobs: (workflow.jobs || []).filter(job => !job.runOnly), requests,
      progress: pending ? null : { ...workflow.progress, done: workflow.progress?.completed || 0 },
      scheduled: workflow.IS_ENABLED !== false && Boolean(workflow.IS_SCHEDULE_ENABLED)
    }
  })
  const count = status => workflows.filter(workflow => workflow.lastStatus === status).length
  const requests = workflows.flatMap(workflow => workflow.requests.map(request => ({ ...request,
    workflowId: workflow.workflowId, workflowName: workflow.workflowName, workflowGroup: workflow.workflowGroup })))
  const jobs = workflows.flatMap(workflow => workflow.jobs)
  const countRequest = status => requests.filter(request => request.displayStatus === status).length
  return { workflows, requests, source: snapshot.source, warming: snapshot.warming, error: snapshot.error,
    summary: { total: workflows.length, success: count('SUCCESS'), failed: count('FAILED'), warning: count('WARNING'),
      noResult: count('NO RESULT') + count('NOT RUN'),
      resultCount: workflows.filter(w => ['SUCCESS', 'WARNING', 'FAILED', 'CANCELLED', 'SKIPPED'].includes(w.lastStatus)).length,
      running: countRequest('STARTED'), queued: countRequest('QUEUED'), planned: countRequest('PLANNED'),
      blocked: countRequest('BLOCKED'), needsReview: countRequest('NEEDS REVIEW'),
      activePlans: new Set(requests.map(r => r.cascadeId || r.runId).filter(Boolean)).size,
      jobs: jobs.length, enabledJobs: jobs.filter(job => job.JOB_IS_ENABLED !== false).length,
      failedJobs: jobs.filter(job => (postgres ? job.lastResult : job.run)?.status === 'FAILED').length,
      scheduled: workflows.filter(workflow => workflow.scheduled).length },
    engine: { status: snapshot.error ? 'FAILED' : snapshot.warming ? 'INITIATING' : !snapshot.runsEnabled ? 'DISABLED'
      : postgres ? !engineHealth ? 'UNKNOWN' : engineHealth.ok ? 'READY' : 'DEGRADED' : 'READY' }
  }
}
