import test from 'node:test'
import assert from 'node:assert/strict'
import { dashboardOverview } from './dashboard.js'

test('dashboard counts workflow roots and assigned jobs from the new monitor', () => {
  const result = dashboardOverview({ runsEnabled: true, rows: [
    { WORKFLOW_ID: 'a', WORKFLOW_NAME: 'Load', IS_SCHEDULE_ENABLED: true,
      run: { status: 'RUNNING', runId: 'current', start: '2026-11-13T08:00:00Z' },
      progress: { total: 3, completed: 2, percent: 67 },
      jobs: [{ JOB_ID: 'one', run: { status: 'SUCCESS' } }, { JOB_ID: 'two', JOB_IS_ENABLED: false }, { JOB_ID: 'removed', runOnly: true }] },
    { WORKFLOW_ID: 'b', run: { status: 'FAILED' }, jobs: [{ JOB_ID: 'three', run: { status: 'FAILED' } }] },
    { WORKFLOW_ID: 'c', run: { status: 'NOT RUN' }, jobs: [] }
  ] })
  assert.equal(result.summary.total, 3)
  assert.equal(result.summary.failed, 1)
  assert.equal(result.summary.running, 1)
  assert.equal(result.summary.queued, 0)
  assert.equal(result.summary.jobs, 3)
  assert.equal(result.summary.enabledJobs, 2)
  assert.equal(result.summary.failedJobs, 1)
  assert.equal(result.summary.scheduled, 1)
  assert.equal(result.workflows[0].progress.done, 2)
  assert.equal(result.workflows[0].lastRunId, 'current')
  assert.equal(result.engine.status, 'READY')
})

test('pending manual submissions replace previous results while claimed workflows count as queued', () => {
  const result = dashboardOverview({ rows: [
    { WORKFLOW_ID: 'a', run: { status: 'SUCCESS', runId: 'old' }, jobs: [] },
    { WORKFLOW_ID: 'b', run: { status: 'CLAIMED' }, jobs: [] }
  ], submissions: [{ workflowId: 'a', status: 'INITIATING', submittedAt: '2026-11-13T12:00:00Z' }] })
  assert.equal(result.summary.queued, 2)
  assert.equal(result.summary.success, 0)
  assert.equal(result.workflows[0].progress, null)
  assert.equal(result.workflows[0].lastStartTime, '2026-11-13T12:00:00Z')
})

const ready = { ok: true }
const result = status => ({ status, runId: 'old', start: '2026-12-03T08:00:00Z', end: '2026-12-03T08:01:00Z' })
const request = (status, plan = 'plan-a') => ({ status, planStatus: 'RUNNING', cascadeId: plan, runId: plan + '-run', jobs: [{ status: 'QUEUED' }] })

test('PostgreSQL separates completed outcomes from multiple active workflow plans', () => {
  const view = dashboardOverview({ source: 'POSTGRES', runsEnabled: true, rows: [
    { WORKFLOW_ID: 'a', lastResult: result('FAILED'), run: { status: 'RUNNING' },
      requests: [request('RUNNING'), request('WAITING', 'plan-b')],
      jobs: [{ JOB_ID: 'a-job', lastResult: result('FAILED'), run: { status: 'SUCCESS' } }] },
    { WORKFLOW_ID: 'b', lastResult: result('SUCCESS'), requests: [request('SUCCESS')], jobs: [] },
    { WORKFLOW_ID: 'c', lastResult: result('WARNING'), requests: [request('BLOCKED')], jobs: [] },
    { isUnassigned: true, jobs: [{ JOB_ID: 'orphan' }] }
  ] }, ready)
  assert.equal(view.summary.total, 3)
  assert.equal(view.summary.failed, 1)
  assert.equal(view.summary.success, 1)
  assert.equal(view.summary.warning, 1)
  assert.equal(view.summary.resultCount, 3)
  assert.equal(view.summary.failedJobs, 1)
  assert.equal(view.summary.activePlans, 2)
  assert.equal(view.summary.running, 1)
  assert.equal(view.summary.planned, 1)
  assert.equal(view.summary.blocked, 1)
  assert.deepEqual(view.requests.map(r => r.displayStatus), ['STARTED', 'PLANNED', 'SUCCEEDED', 'BLOCKED'])
  assert.equal(view.workflows[0].lastStatus, 'FAILED')
})

test('finished plans vanish without losing last results or counting independent jobs as workflow outcomes', () => {
  const view = dashboardOverview({ source: 'POSTGRES', runsEnabled: true, rows: [
    { WORKFLOW_ID: 'a', lastResult: result('FAILED'), run: { status: 'SUCCESS', mode: 'JOB_ONLY' },
      requests: [{ ...request('SUCCESS'), planStatus: 'SUCCESS' }], jobs: [] },
    { WORKFLOW_ID: 'b', requests: [], jobs: [], IS_ENABLED: false, IS_SCHEDULE_ENABLED: true }
  ] }, ready)
  assert.equal(view.summary.activePlans, 0)
  assert.equal(view.summary.failed, 1)
  assert.equal(view.summary.success, 0)
  assert.equal(view.summary.noResult, 1)
  assert.equal(view.summary.scheduled, 0)
  assert.deepEqual(view.requests, [])
})

test('job-only requests remain visible and UNKNOWN requires review rather than counting as queued', () => {
  const view = dashboardOverview({ source: 'POSTGRES', runsEnabled: true, rows: [
    { WORKFLOW_ID: 'a', requests: [{ ...request('UNKNOWN'), mode: 'JOB_ONLY' }], jobs: [] }
  ] }, ready)
  assert.equal(view.requests[0].mode, 'JOB_ONLY')
  assert.equal(view.requests[0].displayStatus, 'NEEDS REVIEW')
  assert.equal(view.summary.needsReview, 1)
  assert.equal(view.summary.queued, 0)
})

test('engine readiness requires real runtime checks and keeps execution controls separate', () => {
  const snapshot = { source: 'POSTGRES', runsEnabled: true, rows: [] }
  assert.equal(dashboardOverview(snapshot).engine.status, 'UNKNOWN')
  assert.equal(dashboardOverview(snapshot, { ok: false }).engine.status, 'DEGRADED')
  assert.equal(dashboardOverview(snapshot, ready).engine.status, 'READY')
  assert.equal(dashboardOverview({ ...snapshot, runsEnabled: false }, ready).engine.status, 'DISABLED')
  assert.equal(dashboardOverview({ ...snapshot, error: 'Offline' }, ready).engine.status, 'FAILED')
})
