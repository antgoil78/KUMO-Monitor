import { test, expect } from '@playwright/test'

const base = { jobId: null, trigger: null, parentId: null, success: null, warning: null, error: null, sql: '', allow: true, parentMustBeNewer: false, issue: '' }
const initialRows = [
  { ...base, id: 'a', workflowId: 'a', name: 'Parent A' },
  { ...base, id: 'b', workflowId: 'b', name: 'Parent B' },
  { ...base, id: 'child', workflowId: 'child', name: 'Child' },
  { ...base, id: 'assigned', workflowId: 'child', name: 'Assigned job', jobId: 'job', parentId: 'child', trigger: 'DEP' }
]
const node = (page, id) => page.locator(`.dependency-canvas .react-flow__node[data-id="${id}"]`)
const position = card => card.evaluate(element => element.style.transform)

async function setup(page, source = 'SNOWFLAKE') {
  const state = { submissions: [], errors: [], rejectSave: false }
  const postgres = source === 'POSTGRES'
  const path = postgres ? '/api/orchestration/task-engine/configuration' : '/api/orchestration/configuration'
  let configuration = { ok: true, source, rows: structuredClone(initialRows), workflows: [], jobs: [], revision: 'r0' }
  await page.addInitScript(() => { window.EventSource = class { addEventListener() {} close() {} } })
  page.on('pageerror', error => state.errors.push(error.message))
  await page.route('**/api/**', async route => {
    const request = route.request(), pathname = new URL(request.url()).pathname
    let body = { ok: true }
    if (pathname === '/api/health') body = { ok: true, environment: 'DEV', legacyEngineRetired: true, taskPrototypeEnabled: postgres, postgresEnginePrimary: postgres }
    if (pathname === '/api/session') body = { ok: true, displayName: 'Tester' }
    if (pathname === path) {
      if (request.method() === 'PUT') {
        if (state.rejectSave) return route.fulfill({ status: 409, json: { error: 'Configuration changed since loading.' } })
        state.submissions.push(request.postDataJSON())
        configuration = { ...configuration, rows: state.submissions.at(-1).rows, revision: `r${state.submissions.length}` }
      }
      body = configuration
    }
    await route.fulfill({ json: body })
  })
  await page.goto('/?page=orchestrationDependencies')
  await page.getByRole('button', { name: 'Drag & drop', exact: true }).click()
  await expect(node(page, 'child')).toBeVisible()
  return state
}

async function drag(page, child, parent) {
  const from = await node(page, child).locator('.workflow-flow-group-icon').boundingBox()
  const to = await node(page, parent).locator('.workflow-flow-group-icon').boundingBox()
  await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2)
  await page.mouse.down()
  await page.mouse.move(to.x + to.width / 2, to.y + to.height / 2, { steps: 20 })
  await page.mouse.up()
}

for (const source of ['SNOWFLAKE', 'POSTGRES']) {
  test(`child dropped on parent opens rules and saves a shared draft to ${source}`, async ({ page }) => {
    const state = await setup(page, source)
    const before = await position(node(page, 'child'))
    await drag(page, 'child', 'a')
    const dialog = page.getByRole('dialog', { name: 'Add parent · Child', exact: true })
    await expect(dialog.getByLabel('Parent workflow', { exact: true })).toHaveValue('a')
    await expect(dialog.locator('.od-relationship')).toHaveText('ParentParent A→ ChildChild')
    await expect(dialog.getByRole('combobox', { name: 'Child success rule' })).toHaveValue('true')
    await dialog.getByRole('combobox', { name: 'Child warning rule' }).selectOption('')
    if (source === 'SNOWFLAKE') await dialog.getByLabel('SQL condition', { exact: true }).fill('SELECT TRUE')
    if (source === 'SNOWFLAKE') await page.screenshot({ path: test.info().outputPath('parent-rules-dialog.png'), fullPage: true })
    await dialog.getByRole('button', { name: 'Add parent', exact: true }).click()
    expect(await position(node(page, 'child'))).toEqual(before)
    await expect(page.locator('.react-flow__edge')).toHaveCount(1)
    await expect(page.getByRole('button', { name: 'Save changes', exact: true })).toBeEnabled()
    expect(state.submissions).toEqual([])
    await page.getByRole('button', { name: 'Configuration', exact: true }).click()
    await expect(page.getByRole('button', { name: 'Remove Parent A parent from Child' })).toBeVisible()
    await page.getByRole('button', { name: 'Drag & drop', exact: true }).click()
    await page.getByRole('button', { name: 'Save changes', exact: true }).click()
    await expect(page.locator('.od-message')).toContainText('saved')
    expect(state.submissions).toHaveLength(1)
    expect(state.submissions[0]).toMatchObject({ revision: 'r0' })
    expect(state.submissions[0].rows.find(row => row.id === 'child')).toMatchObject({ parentId: 'a', success: true, warning: null, error: false, parentMustBeNewer: true })
    expect(state.submissions[0].rows.filter(row => row.jobId)).toEqual([initialRows[3]])
    await page.reload()
    await page.getByRole('button', { name: 'Drag & drop', exact: true }).click()
    await expect(page.locator('.react-flow__edge')).toHaveCount(1)
    expect(state.errors).toEqual([])
  })
}

test('cancel restores the card and existing connections can be edited, removed and discarded', async ({ page }) => {
  const state = await setup(page)
  const before = await position(node(page, 'child'))
  await drag(page, 'child', 'a')
  await page.getByRole('dialog').getByRole('button', { name: 'Cancel', exact: true }).click()
  expect(await position(node(page, 'child'))).toEqual(before)
  await expect(page.locator('.react-flow__edge')).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Save changes', exact: true })).toBeDisabled()
  await drag(page, 'child', 'a')
  await page.getByRole('dialog').getByRole('button', { name: 'Add parent', exact: true }).click()
  const edge = page.locator('.react-flow__edge').first()
  await edge.focus()
  await page.keyboard.press('Enter')
  const dialog = page.getByRole('dialog', { name: 'Parent rules · Child', exact: true })
  await dialog.getByLabel('Allow', { exact: true }).selectOption('false')
  await dialog.getByRole('button', { name: 'Apply rules', exact: true }).click()
  await expect(edge).toContainText('Skip')
  await page.getByRole('button', { name: 'Save changes', exact: true }).click()
  await expect(page.locator('.od-message')).toContainText('saved')
  expect(state.submissions[0].rows.find(row => row.id === 'child').allow).toBe(false)
  await page.getByRole('button', { name: 'Arrange workflows', exact: true }).click()
  await edge.locator('.react-flow__edge-textwrapper').click()
  await page.getByRole('dialog').getByRole('button', { name: 'Remove parent', exact: true }).click()
  await expect(edge).toHaveCount(0)
  await page.getByRole('button', { name: 'Discard changes', exact: true }).click()
  await expect(edge).toHaveCount(1)
  await expect(edge).toContainText('Skip')
  await expect(page.getByRole('button', { name: 'Save changes', exact: true })).toBeDisabled()
  expect(state.errors).toEqual([])
})

test('duplicates and cycles are rejected; multiple parents and failed saves retain a valid draft', async ({ page }) => {
  const state = await setup(page)
  await drag(page, 'child', 'a')
  await page.getByRole('dialog').getByRole('button', { name: 'Add parent', exact: true }).click()
  await drag(page, 'child', 'a')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.locator('.dependency-canvas-feedback')).toContainText('already exists')
  await drag(page, 'a', 'child')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.locator('.dependency-canvas-feedback')).toContainText('cycle')
  await drag(page, 'child', 'b')
  const dialog = page.getByRole('dialog')
  await expect(dialog.locator('.od-parent-summary')).toContainText('Parent A')
  await expect(dialog.getByLabel('Parent workflow', { exact: true })).toHaveValue('b')
  await dialog.getByRole('button', { name: 'Add parent', exact: true }).click()
  await expect(page.locator('.react-flow__edge')).toHaveCount(2)
  state.rejectSave = true
  await page.getByRole('button', { name: 'Save changes', exact: true }).click()
  await expect(page.getByRole('alert')).toContainText('Configuration changed')
  await expect(page.locator('.react-flow__edge')).toHaveCount(2)
  state.rejectSave = false
  await page.getByRole('button', { name: 'Save changes', exact: true }).click()
  await expect(page.locator('.od-message')).toContainText('saved')
  expect(state.submissions[0].rows.filter(row => !row.jobId && row.workflowId === 'child')).toHaveLength(2)
  expect(state.errors).toEqual([])
  await page.getByRole('button', { name: 'Arrange workflows', exact: true }).click()
  await expect.poll(async () => {
    const child = await node(page, 'child').boundingBox(), parent = await node(page, 'a').boundingBox()
    return child.x > parent.x + parent.width
  }).toBe(true)
  await page.screenshot({ path: test.info().outputPath('dependency-canvas.png'), fullPage: true })
})
