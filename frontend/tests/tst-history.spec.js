import { test, expect } from '@playwright/test'

test('TST uses PostgreSQL by default and loads the Snowflake archive only on request', async ({ page }) => {
  await page.clock.install({ time: new Date('2026-11-30T10:00:00Z') })
  await page.addInitScript(() => {
    sessionStorage.setItem('kumoConfigurationSource', 'SNOWFLAKE')
    window.EventSource = class { addEventListener() {} close() {} }
  })
  const requests = []
  const run = (name, id) => ({ runId: id, workflowId: 'wf', workflowName: name, workflowGroup: 'TST',
    status: 'SUCCESS', requestedAt: '2026-11-29T10:00:00Z', start: '2026-11-29T10:00:00Z', end: '2026-11-29T10:00:01Z', jobs: [] })
  await page.route('**/api/**', async route => {
    const path = new URL(route.request().url()).pathname
    requests.push(path)
    let body = { ok: true }
    if (path === '/api/health') body = { ok: true, environment: 'TST', taskPrototypeEnabled: true, postgresEnginePrimary: true }
    if (path === '/api/session') body = { ok: true, userName: 'TST_TESTER', displayName: 'TST tester' }
    if (path === '/api/orchestration/task-engine/monitor') body = { ok: true, rows: [], warnings: [], generatedAt: '2026-11-30T10:00:00Z' }
    if (path.endsWith('/history')) body = { ok: true, generatedAt: '2026-11-30T10:00:00Z', nextCursor: null,
      runs: [path.includes('/task-engine/') ? run('Current TST run', 'current') : run('Earlier TST run', 'earlier')] }
    await route.fulfill({ json: body })
  })
  await page.goto('/?page=orchestrationHistory')
  await expect(page.locator('strong').getByText('Current TST run', { exact: true })).toBeVisible()
  expect(requests).not.toContain('/api/orchestration/history')
  await page.getByRole('combobox', { name: 'Execution history source' }).selectOption('SNOWFLAKE')
  await expect(page.locator('strong').getByText('Earlier TST run', { exact: true })).toBeVisible()
  await expect(page.locator('strong').getByText('Current TST run', { exact: true })).toHaveCount(0)
  const count = requests.filter(path => path === '/api/orchestration/history').length
  await page.clock.fastForward(60000)
  expect(requests.filter(path => path === '/api/orchestration/history')).toHaveLength(count)
  expect(requests).not.toContain('/api/orchestration/monitor')
  await page.getByRole('combobox', { name: 'Execution history source' }).selectOption('POSTGRES')
  await expect(page.locator('strong').getByText('Current TST run', { exact: true })).toBeVisible()
  await expect(page.locator('strong').getByText('Earlier TST run', { exact: true })).toHaveCount(0)
})
