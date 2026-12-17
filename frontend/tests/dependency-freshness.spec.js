import { test, expect } from '@playwright/test'

test('freshness saves independently for each parent while preserving job assignments', async ({ page }) => {
  await page.addInitScript(() => { window.EventSource = class { addEventListener() {} close() {} } })
  const errors = [], submissions = []
  page.on('pageerror', error => errors.push(error.message))
  const base = { jobId: null, trigger: null, parentId: null, success: null, warning: null, error: null, sql: '', allow: true, parentMustBeNewer: false }
  const rows = [
    { ...base, id: 'wf2', workflowId: 'wf2', name: 'WF2' },
    { ...base, id: 'wf3', workflowId: 'wf3', name: 'WF3' },
    { ...base, id: 'wf4', workflowId: 'wf4', name: 'WF4', parentId: 'wf2', trigger: 'DEP', parentMustBeNewer: true },
    { ...base, id: 'wf4-rule3', workflowId: 'wf4', name: 'WF4', parentId: 'wf3', trigger: 'DEP', parentMustBeNewer: true },
    { ...base, id: 'job4', workflowId: 'wf4', name: 'Dummy job', jobId: 'job', parentId: 'wf4', trigger: 'DEP' }
  ]
  let configuration = { ok: true, source: 'DEV', rows, jobs: [], workflows: [], revision: 'r1' }
  let visual = { ok: true, revision: 0, layout: { positions: {}, notes: [] } }
  await page.route('**/api/**', async route => {
    const request = route.request(), path = new URL(request.url()).pathname
    let body = { ok: true }
    if (path === '/api/health') body = { ok: true, environment: 'DEV', legacyEngineRetired: true }
    if (path === '/api/session') body = { ok: true, userName: 'TESTER', displayName: 'Tester' }
    if (path === '/api/orchestration/configuration') {
      if (request.method() === 'PUT') {
        submissions.push(request.postDataJSON())
        configuration = { ...configuration, rows: submissions.at(-1).rows, revision: 'r2' }
      }
      body = configuration
    }
    if (path === '/api/orchestration/configuration/layout') {
      if (request.method() === 'PUT') visual = { ok: true, revision: visual.revision + 1, layout: request.postDataJSON().layout }
      body = visual
    }
    await route.fulfill({ json: body })
  })
  await page.goto('/?page=orchestrationDependencies')
  await expect(page.locator('.dependency-canvas .react-flow__node')).toHaveCount(3)
  await expect(page.locator('.dependency-canvas')).not.toContainText('Dummy job')
  const edge = id => page.locator(`.react-flow__edge[data-id="${id}"]`)
  await edge('wf4').focus()
  await page.keyboard.press('Enter')
  await expect(page.getByRole('dialog').getByRole('checkbox')).toBeChecked()
  await page.getByRole('dialog').getByRole('checkbox').uncheck()
  await page.getByRole('dialog').getByRole('button', { name: 'Apply rules', exact: true }).click()
  await expect(page.locator('.dependency-save-status')).toHaveText('Live · All changes saved', { timeout: 10000 })
    expect(submissions).toHaveLength(1)
  expect(submissions[0].rows.find(row => row.id === 'wf4').parentMustBeNewer).toBe(false)
  expect(submissions[0].rows.find(row => row.id === 'wf4-rule3').parentMustBeNewer).toBe(true)
  expect(submissions[0].rows.find(row => row.id === 'job4')).toEqual(rows[4])
  await edge('wf4-rule3').focus()
  await page.keyboard.press('Enter')
  await expect(page.getByRole('dialog').getByRole('checkbox')).toBeChecked()
  expect(errors).toEqual([])
})
