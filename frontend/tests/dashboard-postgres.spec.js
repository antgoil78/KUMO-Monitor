import { test, expect } from '@playwright/test'

const stamp = '2026-12-03T08:00:00Z'
const lastResult = status => ({ status, runId: 'previous', start: stamp, end: stamp })
const request = (status, plan) => ({ status, cascadeId: plan, runId: plan + '-run', planStatus: 'RUNNING', jobs: [{ status: 'QUEUED' }] })

async function setup(page, { autoConnect = true } = {}) {
  await page.clock.install({ time: new Date(stamp) })
  await page.addInitScript(autoConnect => {
    window.__streams = []
    window.EventSource = class {
      constructor(url) { this.url = url; this.listeners = {}; window.__streams.push(this); if (autoConnect) queueMicrotask(() => this.onopen?.()) }
      addEventListener(type, handler) { this.listeners[type] = handler }
      close() { this.closed = true }
    }
  }, autoConnect)
  const state = { paths: [], fail: false, errors: [], data: {
    ok: true, source: 'POSTGRES',
    health: { ok: true, postgresEnginePrimary: true, snowflakeConfigured: true },
    engineHealth: { ok: true, checks: { database: true, schema: true, configuration: true, worker: true, scheduler: true } },
    ping: { status: 'ON_DEMAND' }, realtime: { clientCount: 1, clients: [], pollingActive: false },
    monitor: { source: 'POSTGRES', runsEnabled: true, rows: [
      { WORKFLOW_ID: 'wf1', WORKFLOW_NAME: 'WF1', WORKFLOW_GROUP: 'DEV', lastResult: lastResult('FAILED'),
        run: { status: 'RUNNING' }, requests: [request('RUNNING', 'plan-one'), request('WAITING', 'plan-two')],
        jobs: [{ JOB_ID: 'job1', lastResult: lastResult('FAILED') }] },
      { WORKFLOW_ID: 'wf2', WORKFLOW_NAME: 'WF2', WORKFLOW_GROUP: 'DEV', lastResult: lastResult('SUCCESS'), requests: [], jobs: [] },
      { WORKFLOW_ID: 'wf3', WORKFLOW_NAME: 'WF3', WORKFLOW_GROUP: 'DEV', lastResult: lastResult('WARNING'), requests: [request('BLOCKED', 'plan-one')], jobs: [] },
      { isUnassigned: true, WORKFLOW_ID: 'orphan', WORKFLOW_NAME: 'Unassigned jobs', jobs: [] }
    ] }
  } }
  page.on('pageerror', error => state.errors.push(error.message))
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname
    state.paths.push(path)
    let body = { ok: true }
    if (path === '/api/health') body = { ok: true, environment: 'DEV', taskPrototypeEnabled: true, postgresEnginePrimary: true, legacyEngineRetired: true }
    if (path === '/api/session') body = { ok: true, userName: 'TESTER', displayName: 'Tester' }
    if (path === '/api/dashboard') {
      if (state.fail) return route.fulfill({ status: 503, json: { error: 'Offline' } })
      body = state.data
    }
    if (path === '/api/dashboard/lim-attention') body = { hasAttention: false, summary: {}, attention: [] }
    await route.fulfill({ json: body })
  })
  await page.goto('/?page=dashboard')
  await expect(page.getByRole('heading', { name: 'Dashboard', exact: true })).toBeVisible()
  await expect(page.locator('.health-list')).toContainText('READY')
  return state
}

const healthRow = (page, label) => page.locator('.health-row').filter({ has: page.getByText(label, { exact: true }) })
const metric = (page, label) => page.locator('.metric-card').filter({ has: page.getByText(label, { exact: true }) })

test('Dashboard uses PostgreSQL plan statuses and preserves latest completed results', async ({ page }) => {
  const state = await setup(page)
  await expect(metric(page, 'Total workflows').locator('.metric-value-row > strong')).toHaveText('3')
  await expect(metric(page, 'Active execution plans').locator('.metric-value-row > strong')).toHaveText('2')
  await expect(metric(page, 'Latest failed results').locator('.metric-value-row > strong')).toHaveText('1')
  await expect(page.locator('.active-card .active-run')).toHaveCount(3)
  await expect(page.locator('.active-card')).toContainText('STARTED')
  await expect(page.locator('.active-card')).toContainText('PLANNED')
  await expect(page.locator('.active-card')).toContainText('BLOCKED')
  await expect(page.locator('.activity-card')).toContainText('FAILED')
  await expect(page.locator('.activity-card')).toContainText('WARNING')
  await expect(page.locator('.risk-card')).toContainText('WF1')
  expect(state.paths).not.toContain('/api/snowflake/ping')
  expect(state.paths).not.toContain('/api/orchestration/monitor')
  expect(state.paths).not.toContain('/api/dashboard/lim-attention')
  expect(state.errors).toEqual([])
})

test('completed plans disappear on refresh without clearing historical failures', async ({ page }) => {
  const state = await setup(page)
  state.data.monitor.rows.forEach(row => { row.requests = [] })
  await page.clock.fastForward(11000)
  await expect(page.locator('.active-card')).toContainText('No active execution plans.')
  await expect(metric(page, 'Active execution plans').locator('.metric-value-row > strong')).toHaveText('0')
  await expect(metric(page, 'Latest failed results').locator('.metric-value-row > strong')).toHaveText('1')
})

test('connecting is neutral, reconnecting is amber, and snapshots continue after an SSE failure', async ({ page }) => {
  const state = await setup(page, { autoConnect: false })
  await expect(page.locator('.corona-connection.connecting')).toContainText('Realtime connecting')
  await expect(page.locator('.corona-connection.disconnected')).toHaveCount(0)
  await page.evaluate(() => window.__streams.at(-1).onopen())
  await expect(page.locator('.corona-connection.connected')).toContainText('Realtime connected')
  await page.evaluate(() => window.__streams.at(-1).onerror())
  await expect(page.locator('.corona-connection.reconnecting')).toContainText('Realtime reconnecting')
  await expect(healthRow(page, 'Browser connection').locator('.health-led')).toHaveClass('health-led queued')
  const before = state.paths.filter(path => path === '/api/dashboard').length
  await page.clock.fastForward(11000)
  await expect.poll(() => state.paths.filter(path => path === '/api/dashboard').length).toBeGreaterThan(before)
  expect(state.paths).not.toContain('/api/snowflake/ping')
  const streamUrl = await page.evaluate(() => window.__streams.at(-1).url)
  expect(streamUrl).toContain('orchestrationSource=POSTGRES')
})

test('idle Snowflake is neutral and stopped runtime processes remain real health failures', async ({ page }) => {
  const state = await setup(page)
  await expect(healthRow(page, 'Snowflake execution').locator('.health-led')).toHaveClass('health-led muted')
  await expect(page.getByText('Snowflake unavailable', { exact: true })).toHaveCount(0)
  state.data.engineHealth.ok = false
  state.data.engineHealth.checks.worker = state.data.engineHealth.checks.scheduler = false
  await page.clock.fastForward(11000)
  await expect(healthRow(page, 'Execution worker').locator('.health-led')).toHaveClass('health-led failed')
  await expect(healthRow(page, 'Scheduler').locator('.health-led')).toHaveClass('health-led failed')
  await expect(healthRow(page, 'PostgreSQL').locator('.health-led')).toHaveClass('health-led success')
  await expect(healthRow(page, 'Workflow engine')).toContainText('DEGRADED')
})

test('LIM readiness is checked only when requested', async ({ page }) => {
  const state = await setup(page)
  await expect(page.locator('.lim-attention-card')).toContainText('Readiness not checked')
  await page.clock.fastForward(65000)
  expect(state.paths).not.toContain('/api/dashboard/lim-attention')
  await page.getByRole('button', { name: 'Check LIM readiness', exact: true }).click()
  await expect(page.locator('.lim-attention-card')).toContainText('Ingestion is ready')
  expect(state.paths.filter(path => path === '/api/dashboard/lim-attention')).toHaveLength(1)
  await page.clock.fastForward(65000)
  expect(state.paths.filter(path => path === '/api/dashboard/lim-attention')).toHaveLength(1)
})

test('failed refreshes expose stale results and clear the previous green health indication', async ({ page }) => {
  const state = await setup(page)
  state.fail = true
  await page.clock.fastForward(11000)
  await expect(page.getByRole('alert')).toContainText('Displayed results may be stale')
  await expect(metric(page, 'Latest failed results').locator('.metric-value-row > strong')).toHaveText('1')
  await expect(healthRow(page, 'Backend API').locator('.health-led')).toHaveClass('health-led failed')
  await expect(healthRow(page, 'Workflow engine')).toContainText('UNKNOWN')
  state.fail = false
  await page.clock.fastForward(11000)
  await expect(healthRow(page, 'Workflow engine')).toContainText('READY')
  await expect(page.getByRole('alert')).toHaveCount(0)
})

test('database outages show PostgreSQL errors without replacing last results with an empty success state', async ({ page }) => {
  const state = await setup(page)
  state.data.monitor = { source: 'POSTGRES', rows: [], error: 'PostgreSQL workflow data is unavailable' }
  state.data.engineHealth = { ok: false, checks: { database: false, worker: null, scheduler: null }, error: 'Health checks are unavailable' }
  await page.clock.fastForward(11000)
  await expect(page.getByRole('alert')).toContainText('PostgreSQL workflow data is unavailable')
  await expect(healthRow(page, 'PostgreSQL').locator('.health-led')).toHaveClass('health-led failed')
  await expect(healthRow(page, 'Execution worker')).toContainText('Not checked')
  await expect(metric(page, 'Latest failed results').locator('.metric-value-row > strong')).toHaveText('1')
  expect(state.paths).not.toContain('/api/snowflake/ping')
})

test('hidden tabs pause Dashboard reads and resume on visibility', async ({ page }) => {
  const state = await setup(page)
  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => window.__hidden ? 'hidden' : 'visible' })
    window.__hidden = true
    document.dispatchEvent(new Event('visibilitychange'))
  })
  const before = state.paths.filter(path => path === '/api/dashboard').length
  await page.clock.fastForward(31000)
  expect(state.paths.filter(path => path === '/api/dashboard')).toHaveLength(before)
  await page.evaluate(() => { window.__hidden = false; document.dispatchEvent(new Event('visibilitychange')) })
  await expect.poll(() => state.paths.filter(path => path === '/api/dashboard').length).toBeGreaterThan(before)
})

test('client information explains PostgreSQL refresh without flagging stopped Snowflake polling as unhealthy', async ({ page }) => {
  await setup(page)
  await page.getByRole('button', { name: 'Show client polling information' }).click()
  await expect(page.getByRole('dialog')).toContainText('Dashboard snapshots refresh every 10s from PostgreSQL')
  await expect(page.getByRole('dialog')).toContainText('Snowflake background polling is not required')
  await expect(page.locator('.polling-client-state .topbar-dot.failed')).toHaveCount(0)
})
