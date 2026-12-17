import { test, expect } from '@playwright/test'

const stamp = '2026-12-03T08:00:00Z'
const prefix = '/api/orchestration/task-engine'

async function setup(page, { status = 'SUCCESS', type = 'DBT', job = false, unavailable = false, shared = false } = {}) {
  await page.clock.install({ time: new Date(stamp) })
  await page.addInitScript(() => { window.EventSource = class { addEventListener() {} close() {} } })
  const state = { status, type, unavailable, shared, requests: [], errors: [] }
  page.on('pageerror', error => state.errors.push(error.message))
  await page.route('**/api/**', async route => {
    const url = new URL(route.request().url()), path = url.pathname
    state.requests.push(path + url.search)
    let body = { ok: true }
    if (path === '/api/health') body = { ok: true, environment: 'DEV', taskPrototypeEnabled: true, postgresEnginePrimary: true, legacyEngineRetired: true }
    if (path === '/api/session') body = { ok: true, userName: 'TESTER', displayName: 'Tester' }
    if (path === prefix + '/monitor') {
      const run = { runId: 'node-id', status: state.status, start: stamp, jobs: [] }
      body = { ok: true, source: 'POSTGRES', runsEnabled: true, configurationRevision: 1, submissions: [], warnings: [], worker: { state: 'HEALTHY' },
        rows: [{ WORKFLOW_ID: 'wf', WORKFLOW_NAME: 'WF1', IS_ENABLED: true, source: 'POSTGRES', JOB_EXECUTION_MODE: 'SEQUENTIAL',
          run, execution: run, lastResult: { status: 'SUCCESS', start: stamp, end: stamp }, requests: [],
          planning: { status: 'NO PLAN' }, canRun: false, runUnavailable: 'Execution active',
          progress: { total: 1, succeeded: 0, failed: 0, skipped: 0, completed: 0, percent: 0 },
          jobs: [{ JOB_ID: 'job', JOB_NAME: 'DBT job', JOB_TYPE: state.type === 'SQL' ? 'SQL' : 'DBT', JOB_IS_ENABLED: true, JOB_SEQUENCE: 1,
            run: { runId: 'node-id', executionId: 'attempt-id', status: state.status, start: stamp }, lastResult: { status: 'SUCCESS' } }] }] }
    }
    if (path.endsWith('/log')) {
      const metadataOnly = url.searchParams.get('snowflake') === 'false'
      body = { ok: true, source: 'POSTGRES', history: { WORKFLOW_NAME: job ? 'WF1 / DBT job' : 'WF1', WORKFLOW_TYPE: state.type,
        STATUS: state.status, START_TIME: stamp, END_TIME: state.status === 'SUCCESS' ? stamp : null, TRIGGER_SOURCE: 'MANUAL' },
        jobExecutions: [{ JOB_NAME: 'DBT job', STATUS: state.status, QUERY_ID: 'native-query', STARTED_AT: stamp }],
        modelProgress: state.unavailable || metadataOnly ? [] : [{ MODEL_NAME: 'customer_model', STATUS: 'SUCCESS', PROGRESS: 'FINISHED' }],
        testProgress: state.unavailable || metadataOnly ? [] : [{ MODEL_NAME: 'customer_unique', STATUS: 'SUCCESS', PROGRESS: 'FINISHED' }],
        runLog: state.unavailable || metadataOnly ? [] : [{ LOG_DTTM: stamp, TYPE: 'ERROR', MESSAGE: 'dbt emitted diagnostic details', ORIGIN: 'dbt' }],
        workerEvents: [{ LOG_DTTM: stamp, TYPE: 'TASK_OBSERVED', MESSAGE: 'Worker confirmed native task', ORIGIN: 'PostgreSQL worker' }],
        warnings: state.unavailable ? { runLog: 'Snowflake connection is unavailable' } : {},
        snowflakeLogs: { status: metadataOnly ? 'NOT_REQUESTED' : state.unavailable ? 'UNAVAILABLE' : state.status === 'QUEUED' ? 'NOT_STARTED' : 'LOADED', shared: state.shared } }
    }
    await route.fulfill({ json: body })
  })
  await page.goto('/?page=orchestrationMonitor')
  if (job) {
    await page.getByRole('button', { name: 'Expand all', exact: true }).click()
    await page.getByRole('button', { name: 'Log for DBT job in WF1', exact: true }).click()
  } else await page.getByRole('button', { name: 'Log for workflow WF1', exact: true }).click()
  await expect(page.getByRole('heading', { name: job ? 'WF1 / DBT job' : 'WF1', exact: true })).toBeVisible()
  await expect(page.getByRole('table')).toContainText('native-query')
  return state
}

const logRequests = state => state.requests.filter(path => path.includes('/runs/node-id/log'))

test('DBT logs show Snowflake models, tests and events separately from PostgreSQL worker events', async ({ page }) => {
  const state = await setup(page)
  await page.getByRole('button', { name: /^Models / }).click()
  await expect(page.getByRole('table')).toContainText('customer_model')
  await page.getByRole('button', { name: /^Tests / }).click()
  await expect(page.getByRole('table')).toContainText('customer_unique')
  await page.getByRole('button', { name: /^Event log / }).click()
  await expect(page.getByRole('table')).toContainText('dbt emitted diagnostic details')
  await page.getByRole('button', { name: /^Worker events / }).click()
  await expect(page.getByRole('table')).toContainText('Worker confirmed native task')
  expect(state.errors).toEqual([])
  expect(state.requests.some(path => path.startsWith('/api/executions/'))).toBe(false)
})

test('completed logs stop automatic refresh and still support an explicit Snowflake refresh', async ({ page }) => {
  const state = await setup(page)
  const before = logRequests(state).length
  await page.clock.fastForward(21000)
  expect(logRequests(state)).toHaveLength(before)
  await page.getByRole('button', { name: /Refresh/ }).click()
  await expect.poll(() => logRequests(state).length).toBe(before + 1)
  expect(logRequests(state).at(-1)).toContain('snowflake=true')
})

test('running log refreshes read Snowflake and stop when the execution completes', async ({ page }) => {
  const state = await setup(page, { status: 'RUNNING' })
  const before = logRequests(state).length
  await page.clock.fastForward(5100)
  await expect.poll(() => logRequests(state).length).toBeGreaterThan(before)
  expect(logRequests(state).at(-1)).toContain('snowflake=true')
  state.status = 'SUCCESS'
  await page.clock.fastForward(5100)
  await expect(page.locator('.execution-log-summary')).toContainText('SUCCESS')
  const completed = logRequests(state).length
  await page.clock.fastForward(21000)
  expect(logRequests(state)).toHaveLength(completed)
})

test('queued execution status refreshes avoid Snowflake until jobs start running', async ({ page }) => {
  const state = await setup(page, { status: 'QUEUED' })
  await expect(page.getByText('No native execution has started; Snowflake has not been queried.')).toBeVisible()
  await page.clock.fastForward(5100)
  await expect.poll(() => logRequests(state).at(-1)).toContain('snowflake=false')
  state.status = 'RUNNING'
  await page.clock.fastForward(5100)
  await expect(page.locator('.execution-log-summary')).toContainText('RUNNING')
  await page.clock.fastForward(5100)
  await expect.poll(() => logRequests(state).at(-1)).toContain('snowflake=true')
})

test('Snowflake connection errors preserve job details and worker events and can be refreshed', async ({ page }) => {
  const state = await setup(page, { unavailable: true })
  await expect(page.getByRole('alert')).toContainText('Snowflake logs are unavailable')
  await expect(page.getByRole('table')).toContainText('native-query')
  await page.getByRole('button', { name: /^Worker events / }).click()
  await expect(page.getByRole('table')).toContainText('Worker confirmed native task')
  state.unavailable = false
  await page.getByRole('button', { name: /Refresh/ }).click()
  await expect(page.getByRole('alert')).toHaveCount(0)
  await page.getByRole('button', { name: /^Event log / }).click()
  await expect(page.getByRole('table')).toContainText('dbt emitted diagnostic details')
})

test('job logs keep the selected job identity and disclose shared Snowflake records', async ({ page }) => {
  const state = await setup(page, { job: true, shared: true })
  expect(logRequests(state)[0]).toContain('jobId=job')
  await expect(page.getByText('Snowflake logs are shared by jobs in this workflow execution and may include other jobs.')).toBeVisible()
})

test('SQL execution logs expose events without irrelevant DBT model and test tabs', async ({ page }) => {
  await setup(page, { type: 'SQL' })
  await expect(page.getByRole('button', { name: /^Models / })).toHaveCount(0)
  await expect(page.getByRole('button', { name: /^Tests / })).toHaveCount(0)
  await page.getByRole('button', { name: /^Event log / }).click()
  await expect(page.getByRole('table')).toContainText('dbt emitted diagnostic details')
})

test('mixed SQL and DBT workflows include the DBT progress summary', async ({ page }) => {
  await setup(page, { type: 'MIXED' })
  await expect(page.locator('.execution-log-summary')).toContainText('Models')
  await expect(page.locator('.execution-log-summary')).toContainText('Tests')
})

test('hidden log tabs pause automatic Snowflake reads and resume on visibility', async ({ page }) => {
  const state = await setup(page, { status: 'RUNNING' })
  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => window.__hidden ? 'hidden' : 'visible' })
    window.__hidden = true
    document.dispatchEvent(new Event('visibilitychange'))
  })
  const before = logRequests(state).length
  await page.clock.fastForward(16000)
  expect(logRequests(state)).toHaveLength(before)
  await page.evaluate(() => { window.__hidden = false; document.dispatchEvent(new Event('visibilitychange')) })
  await expect.poll(() => logRequests(state).length).toBeGreaterThan(before)
  expect(logRequests(state).at(-1)).toContain('snowflake=true')
})
