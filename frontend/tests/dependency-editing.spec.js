import { test, expect } from '@playwright/test'

const base = { jobId: null, trigger: null, parentId: null, success: null, warning: null, error: null, sql: '', allow: true, parentMustBeNewer: false, issue: '' }
const initialRows = [
  { ...base, id: 'wf1', workflowId: 'wf1', name: 'Parent A' },
  { ...base, id: 'wf2', workflowId: 'wf2', name: 'Parent B' },
  { ...base, id: 'wf3', workflowId: 'wf3', name: 'Child' },
  { ...base, id: 'job3', workflowId: 'wf3', name: 'Assigned job', jobId: 'job', parentId: 'wf3', trigger: 'DEP' }
]

async function setup(page) {
  await page.addInitScript(() => { window.EventSource = class { addEventListener() {} close() {} } })
  const state = { submissions: [], errors: [], rejectSave: false }
  let configuration = { ok: true, source: 'DEV', rows: structuredClone(initialRows), jobs: [], workflows: [], revision: 'r0' }
  page.on('pageerror', error => state.errors.push(error.message))
  await page.route('**/api/**', async route => {
    const request = route.request(), path = new URL(request.url()).pathname
    let body = { ok: true }
    if (path === '/api/health') body = { ok: true, environment: 'DEV', legacyEngineRetired: true }
    if (path === '/api/session') body = { ok: true, displayName: 'Tester' }
    if (path === '/api/orchestration/configuration') {
      if (request.method() === 'PUT') {
        if (state.rejectSave) return route.fulfill({ status: 409, json: { ok: false, error: 'Configuration changed since loading.' } })
        state.submissions.push(request.postDataJSON())
        configuration = { ...configuration, rows: state.submissions.at(-1).rows, revision: `r${state.submissions.length}` }
      }
      body = configuration
    }
    if (path === '/api/orchestration/configuration/layout') body = { ok: true, revision: 0, layout: { positions: {}, notes: [] } }
    await route.fulfill({ json: body })
  })
  await page.goto('/?page=orchestrationDependencies')
  await expect(page.locator('.dependency-canvas .react-flow__node')).toHaveCount(3)
  return state
}

async function addParent(page, parentId, childId = 'wf3', childName = 'Child') {
  await page.locator('.dependency-canvas').scrollIntoViewIfNeeded()
  await page.locator(`.dependency-canvas .react-flow__node[data-id="${parentId}"] [data-handleid="out-success"]`).focus()
  await page.keyboard.press('Enter')
  await page.locator(`.dependency-canvas .react-flow__node[data-id="${childId}"] [data-handleid="in-input"]`).focus()
  await page.keyboard.press('Enter')
  return page.getByRole('dialog', { name: `Add connection · ${childName}`, exact: true })
}

async function confirmConnection(page) {
  await page.getByRole('dialog').getByRole('button', { name: 'Add connection', exact: true }).click()
}

test('add parents with all conditions, save, reload, and remove parents while retaining assigned jobs', async ({ page }) => {
  const state = await setup(page)
  let dialog = await addParent(page, 'wf1')
  await dialog.getByRole('combobox', { name: 'Child condition' }).selectOption('OnSuccessOrWarning')
  await dialog.getByLabel('SQL condition', { exact: true }).fill('SELECT TRUE')
  await confirmConnection(page)
  await expect(page.locator('.react-flow__edge')).toHaveCount(1)
  expect(state.submissions).toHaveLength(0)
  await page.getByRole('button', { name: 'Save changes', exact: true }).click()
  await expect(page.locator('.od-message')).toContainText('saved to Snowflake')
  expect(state.submissions[0].rows.find(row => row.id === 'wf3')).toMatchObject({
    parentId: 'wf1', trigger: 'DEP', success: true, warning: true, error: false, parentMustBeNewer: true, sql: 'SELECT TRUE', allow: true
  })

  dialog = await addParent(page, 'wf2')
  await expect(dialog.locator('.od-parent-summary')).toContainText('Parent A')
  await dialog.getByLabel("Parent must be newer than the child's last start").uncheck()
  await confirmConnection(page)
  await page.getByRole('button', { name: 'Save changes', exact: true }).click()
  await expect(page.locator('.od-message')).toContainText('saved to Snowflake')
  const links = state.submissions[1].rows.filter(row => !row.jobId && row.workflowId === 'wf3')
  expect(links).toHaveLength(2)
  expect(links[1].id).toMatch(/^[0-9a-f-]{36}$/)
  expect(links[1]).toMatchObject({ parentId: 'wf2', sql: '', allow: true, parentMustBeNewer: false })
  await page.screenshot({ path: test.info().outputPath('dependency-parents.png'), fullPage: true })

  await page.reload()
  await expect(page.locator('.react-flow__edge')).toHaveCount(2)
  await page.locator('.react-flow__edge[data-id="wf3"]').focus()
  await page.keyboard.press('Enter')
  await page.getByRole('dialog').getByRole('button', { name: 'Remove connection', exact: true }).click()
  await expect(page.locator('.od-errors')).toHaveCount(0)
  await page.getByRole('button', { name: 'Save changes', exact: true }).click()
  await expect(page.locator('.od-message')).toContainText('saved to Snowflake')
  expect(state.submissions[2].revision).toBe('r2')
  expect(state.submissions[2].rows.find(row => row.id === 'wf3')).toMatchObject({ parentId: 'wf2', parentMustBeNewer: false })
  await page.locator('.react-flow__edge[data-id="wf3"]').focus()
  await page.keyboard.press('Enter')
  await page.getByRole('dialog').getByRole('button', { name: 'Remove connection', exact: true }).click()
  await page.getByRole('button', { name: 'Save changes', exact: true }).click()
  await expect(page.locator('.od-message')).toContainText('saved to Snowflake')
  expect(state.submissions[3].rows.find(row => row.id === 'wf3')).toEqual(initialRows[2])
  for (const submission of state.submissions) expect(submission.rows.filter(row => row.jobId)).toEqual([initialRows[3]])
  await expect(page.locator('.dependency-canvas')).not.toContainText('Assigned job')
  expect(state.errors).toEqual([])
})

test('cancel and discard restore saved rules; failed saves retain the draft and cycles are rejected', async ({ page }) => {
  const state = await setup(page)
  let dialog = await addParent(page, 'wf1')
  await dialog.getByRole('button', { name: 'Cancel', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Save changes', exact: true })).toBeDisabled()
  dialog = await addParent(page, 'wf1')
  await confirmConnection(page)
  state.rejectSave = true
  await page.getByRole('button', { name: 'Save changes', exact: true }).click()
  await expect(page.getByRole('alert')).toContainText('Configuration changed')
  await expect(page.locator('.react-flow__edge')).toHaveCount(1)
  await page.getByRole('button', { name: 'Discard changes', exact: true }).click()
  await expect(page.locator('.react-flow__edge')).toHaveCount(0)
  dialog = await addParent(page, 'wf1')
  await confirmConnection(page)
  await page.getByRole('button', { name: 'Arrange workflows', exact: true }).click()
  const source = page.locator('.react-flow__node[data-id="wf3"] [data-handleid="out-success"]')
  const target = page.locator('.react-flow__node[data-id="wf1"] [data-handleid="in-input"]')
  // Arrange queues a fitView after updating the node positions. Wait for its
  // render frames before collecting coordinates for the pointer gesture.
  await page.locator('.dependency-canvas').evaluate(canvas => new Promise(resolve => {
    let previous = '', stable = 0
    function settled() {
      const geometry = JSON.stringify([...canvas.querySelectorAll('.react-flow__handle')].map(element => {
        const { x, y, width, height } = element.getBoundingClientRect()
        return [x, y, width, height]
      }))
      stable = geometry === previous ? stable + 1 : 0
      previous = geometry
      if (stable >= 3) resolve()
      else requestAnimationFrame(settled)
    }
    requestAnimationFrame(settled)
  }))
  await source.hover()
  const from = await source.boundingBox()
  const to = await target.boundingBox()
  await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2)
  await page.mouse.down()
  await page.mouse.move(to.x + to.width / 2, to.y + to.height / 2, { steps: 12 })
  await page.mouse.up()
  await expect(page.locator('.dependency-canvas-feedback')).toContainText('cycle')
  await expect(page.locator('.react-flow__edge')).toHaveCount(1)
  expect(state.submissions).toHaveLength(0)
  expect(state.errors).toEqual([])
})
