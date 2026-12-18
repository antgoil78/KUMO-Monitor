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

const pageStores = new WeakMap()
async function setup(page, source = 'SNOWFLAKE', rows = initialRows, shared = null, options = {}) {
  const store = shared || pageStores.get(page) || { layouts: {} }
  pageStores.set(page, store)
  const state = { submissions: [], layoutSubmissions: [], errors: [], rejectSave: false, rejectLayoutSave: false,
    monitorRows: options.monitorRows || [], monitorRequests: 0, rejectMonitor: false, actions: [],
    invalidLayoutReads: options.invalidLayoutReads || 0, runsEnabled: options.runsEnabled, actionError: '', recoveryError: '', actionGate: null }
  const postgres = source === 'POSTGRES'
  const path = postgres ? '/api/orchestration/task-engine/configuration' : '/api/orchestration/configuration'
  let configuration = { ok: true, source, rows: structuredClone(rows), workflows: options.workflows || [], jobs: options.jobs || [], revision: options.revision ?? 'r0', revisions: [{ revision: 1, changed_by: 'Tester', changed_at: '2026-12-08T10:00:00Z' }] }
  await page.addInitScript(() => { window.EventSource = class { addEventListener() {} close() {} } })
  page.on('pageerror', error => state.errors.push(error.message))
  await page.route('**/api/**', async route => {
    const request = route.request(), pathname = new URL(request.url()).pathname
    let body = { ok: true }
    if (pathname === '/api/health') body = { ok: true, environment: 'DEV', legacyEngineRetired: true, taskPrototypeEnabled: postgres, postgresEnginePrimary: postgres }
    if (pathname === '/api/session') body = { ok: true, userName: 'TESTER', displayName: 'Tester' }
    if (pathname === (postgres ? '/api/orchestration/task-engine/monitor' : '/api/orchestration/monitor')) {
      state.monitorRequests++
      if (state.rejectMonitor) return route.fulfill({ status: 503, json: { error: 'Monitor unavailable' } })
      body = { ok: true, rows: state.monitorRows, submissions: [], runsEnabled: state.runsEnabled, configurationRevision: options.revision == null ? undefined : configuration.revision }
      if (state.monitorGate) {
        const gate = state.monitorGate
        state.monitorGate = null
        await gate
      }
    }
    if (/\/graphs\/graph\/runs$|\/recover$|\/recovery-plan$|\/recover-jobs$|\/configuration\/workflows\/[^/]+$/.test(pathname)) {
      const payload = request.postData() ? request.postDataJSON() : null
      state.actions.push({ path: pathname, method: request.method(), payload })
      if (state.actionGate) await state.actionGate
      if (state.actionError) return route.fulfill({ status: 409, json: { error: state.actionError } })
      if (pathname.endsWith('/recovery-plan')) body = { ok: true, previewToken: 'recovery-token' }
      else if (pathname.endsWith('/recover-jobs') && state.recoveryError) return route.fulfill({ status: 409, json: { error: state.recoveryError } })
      else if (request.method() === 'PATCH') {
        const id = pathname.split('/').at(-1)
        configuration = { ...configuration, revision: configuration.revision + 1,
          workflows: configuration.workflows.map(row => row.WORKFLOW_ID === id ? { ...row, IS_ENABLED: payload.enabled } : row) }
        state.monitorRows = state.monitorRows.map(row => row.WORKFLOW_ID === id ? { ...row, IS_ENABLED: payload.enabled, canRun: payload.enabled } : row)
        body = configuration
      } else body = { ok: true, cascadeId: 'accepted-plan' }
    }
    if (pathname === path) {
      if (shared?.live) configuration = shared.configuration || (shared.configuration = configuration)
      if (request.method() === 'PUT') {
        if (state.rejectSave) return route.fulfill({ status: 503, json: { error: 'Configuration unavailable' } })
        if (shared?.live && request.postDataJSON().revision !== configuration.revision) return route.fulfill({ status: 409, json: { error: 'Configuration changed since loading.' } })
        state.submissions.push(request.postDataJSON())
        configuration = { ...configuration, rows: state.submissions.at(-1).rows, revision: shared?.live ? Number(configuration.revision || 0) + 1 : `r${state.submissions.length}` }
        if (shared?.live) shared.configuration = configuration
      }
      body = configuration
    }
    if (pathname === `${path}/layout`) {
      if (request.method() === 'GET' && state.invalidLayoutReads-- > 0) return route.fulfill({ status: 502, contentType: 'text/html', body: '<html>Temporary proxy error</html>' })
      body = store.layouts[source] || { ok: true, revision: 0, layout: { positions: {}, notes: [] } }
      if (request.method() === 'PUT') {
        const draft = request.postDataJSON()
        if (state.rejectLayoutSave) return route.fulfill({ status: 503, json: { error: 'Layout unavailable' } })
        if (draft.revision !== body.revision) return route.fulfill({ status: 409, json: { error: 'The shared layout changed since loading. Discard your draft and refresh before saving again.' } })
        state.layoutSubmissions.push(draft)
        body = store.layouts[source] = { ok: true, revision: body.revision + 1, layout: draft.layout, updated_by: options.actor || 'Tester' }
      }
    }
    await route.fulfill({ json: body })
  })
  await page.goto('/?page=orchestrationDependencies')

  if (rows.length) {
    await expect(node(page, 'child')).toBeVisible()
    // Pointer coordinates must be read after React Flow's initial fit finishes.
    await expect(page.locator('.dependency-canvas .react-flow__viewport')).not.toHaveAttribute('style', /translate\(0px,\s*0px\) scale\(1\)/)
  } else await expect(page.locator('.dependency-canvas')).toBeVisible()
  await page.locator('.dependency-canvas').scrollIntoViewIfNeeded()
  return state
}

async function connect(page, child, parent, toCard = false) {
  await page.locator('.dependency-canvas').scrollIntoViewIfNeeded()
  const output = node(page, parent).locator('[data-handleid="out-output"]')
  const input = node(page, child).locator(toCard ? '.workflow-flow-group-icon' : '[data-handleid="in-input"]')
  await output.click({ trial: true })
  const from = await output.boundingBox()
  const to = await input.boundingBox()
  await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2)
  await page.mouse.down()
  await page.mouse.move(to.x + to.width / 2, to.y + to.height / 2, { steps: 20 })
  await page.mouse.up()
}

async function editConnection(page, id = 'child') {
  const edge = page.locator(`.react-flow__edge[data-id="${id}"]`)
  await edge.focus()
  await page.keyboard.press('Enter')
  return page.getByRole('dialog')
}

const canvasState = page => page.locator('.dependency-canvas').evaluate(canvas => ({
  viewport: canvas.querySelector('.react-flow__viewport').style.transform,
  positions: Object.fromEntries([...canvas.querySelectorAll('.react-flow__node')].map(node => [node.dataset.id, node.style.transform]))
}))

async function moveWorkflow(page, id, x = 70, y = 35) {
  const icon = await node(page, id).locator('.workflow-flow-group-icon').boundingBox()
  await page.mouse.move(icon.x + icon.width / 2, icon.y + icon.height / 2)
  await page.mouse.down()
  await page.mouse.move(icon.x + icon.width / 2 + x, icon.y + icon.height / 2 + y, { steps: 8 })
  await page.mouse.up()
}

async function saveChanges(page) {
  // Canvas edits reach the shared document in an effect after React Flow paints.
  // Let that report settle before accepting a status left over from the last save.
  await page.locator('.dependency-canvas').evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))))
  await expect(page.locator('.dependency-save-status')).toHaveText('Live · All changes saved', { timeout: 10000 })
}

for (const source of ['SNOWFLAKE', 'POSTGRES']) {
  test(`reference styling shows assigned technology icons and live corner badges in ${source}`, async ({ page }) => {
    const assigned = (id, workflowId, jobId) => ({ ...base, id, workflowId, jobId, name: jobId, parentId: workflowId, trigger: 'DEP' })
    const rows = [
      ...initialRows.map(row => row.id === 'child' ? { ...row, name: 'daily_sales_load', parentId: 'a', trigger: 'DEP', success: true, warning: false, error: false } : row),
      { ...base, id: 'child-b', workflowId: 'child', name: 'daily_sales_load', parentId: 'b', trigger: 'DEP', success: true, warning: false, error: false },
      assigned('a-sql', 'a', 'source-query'), assigned('b-dbt', 'b', 'source-models'), { ...assigned('child-dbt', 'child', 'dimension-models'), parentId: 'assigned' }
    ]
    const execution = (id, status, previous = status) => ({ WORKFLOW_ID: id, source,
      run: { status }, lastResult: { status: previous }, jobs: [], requests: [],
      planning: { status: status === 'RUNNING' ? 'RUNNING' : 'NO PLAN', waitingCount: 0 } })
    const state = await setup(page, source, rows, null, {
      jobs: [{ JOB_ID: 'source-query', JOB_TYPE: 'SQL' }, { JOB_ID: 'source-models', JOB_TYPE: 'DBT' },
        { JOB_ID: 'job', JOB_TYPE: 'SQL' }, { JOB_ID: 'dimension-models', JOB_TYPE: 'DBT' }, { JOB_ID: 'unassigned', JOB_TYPE: 'DBT' }],
      monitorRows: [execution('a', 'RUNNING', 'FAILED'), execution('b', 'SUCCESS'), execution('child', 'FAILED')]
    })
    await expect(node(page, 'a').getByRole('img', { name: 'Snowflake', exact: true })).toBeVisible()
    await expect(node(page, 'a').getByRole('img', { name: 'DBT', exact: true })).toHaveCount(0)
    await expect(node(page, 'b').getByRole('img', { name: 'DBT', exact: true })).toBeVisible()
    await expect(node(page, 'b').getByRole('img', { name: 'Snowflake', exact: true })).toHaveCount(0)
    for (const name of ['DBT', 'Snowflake']) await expect(node(page, 'child').getByRole('img', { name, exact: true })).toBeVisible()
    const single = await node(page, 'a').locator('.dependency-workflow-tile').boundingBox()
    const mixed = await node(page, 'child').locator('.dependency-workflow-tile').boundingBox()
    expect(mixed.width).toBeGreaterThan(single.width)
    expect(mixed.height).toBeCloseTo(single.height, 0)
    await expect(node(page, 'a').getByRole('img', { name: 'Running', exact: true })).toBeVisible()
    await expect(node(page, 'a').locator('.dependency-run-spinner')).toHaveCSS('animation-name', 'dependency-run-spin')
    await expect(node(page, 'b').getByRole('img', { name: 'Successful run', exact: true })).toHaveCSS('background-color', 'rgb(116, 221, 176)')
    await expect(node(page, 'child').getByRole('img', { name: 'Failed run', exact: true })).toHaveCSS('background-color', 'rgb(255, 132, 151)')
    await expect(page.locator('.dependency-canvas')).toHaveCSS('background-color', 'rgb(19, 21, 28)')
    await expect(page.locator('.react-flow__background-pattern.lines')).toHaveCount(1)
    await expect(node(page, 'child').locator('.dependency-workflow-name')).toHaveAttribute('title', 'daily_sales_load')
    await addNote(page, 'When all sources land, build the dimension', 'Blue')
    await expect(page.locator('.dependency-note-heading')).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)')
    await expect(page.locator('.dependency-note')).toHaveCSS('background-color', /0\.11\)/)
    await saveChanges(page)
    const before = await canvasState(page)
    await page.screenshot({ path: test.info().outputPath(`dependency-reference-${source}.png`), fullPage: true })
    state.monitorRows = [execution('a', 'SUCCESS'), execution('b', 'SUCCESS'), execution('child', 'RUNNING', 'FAILED')]
    if (source === 'SNOWFLAKE') await page.evaluate(rows => window.dispatchEvent(new CustomEvent('kumo:realtime', {
      detail: { type: 'orchestration_update', data: { ok: true, rows, submissions: [] } }
    })), state.monitorRows)
    await expect(node(page, 'a').getByRole('img', { name: 'Successful run', exact: true })).toBeVisible()
    await expect(node(page, 'child').getByRole('img', { name: 'Running', exact: true })).toBeVisible()
    expect(await canvasState(page)).toEqual(before)
    await saveChanges(page)
    expect(state.submissions).toEqual([])
    expect(state.errors).toEqual([])
  })
}

for (const source of ['SNOWFLAKE', 'POSTGRES']) {
  test(`live layouts merge distinct edits from two users in ${source}`, async ({ page, browser }) => {
    const shared = { layouts: {} }
    const alice = await setup(page, source, initialRows, shared)
    const context = await browser.newContext({ viewport: { width: 1680, height: 1120 } })
    const other = await context.newPage()
    try {
      const bob = await setup(other, source, initialRows, shared)
      await moveWorkflow(page, 'a', 65, 20)
      await saveChanges(page)
      await expect.poll(async () => (await canvasState(other)).positions.a).toEqual((await canvasState(page)).positions.a)
      await moveWorkflow(other, 'b', -40, 35)
      await addNote(other, 'Shared daily group', 'Red')
      await saveChanges(other)
      await expect(page.locator('.dependency-note-text')).toHaveText('Shared daily group')
      await expect.poll(async () => (await canvasState(page)).positions).toEqual((await canvasState(other)).positions)
      expect(alice.submissions).toEqual([]); expect(bob.submissions).toEqual([])
      expect(alice.errors).toEqual([]); expect(bob.errors).toEqual([])
    } finally { await context.close() }
  })
}

test('undo restores notes and positions one change at a time while retaining the viewport', async ({ page }) => {
  const state = await setup(page, 'POSTGRES')
  const before = await canvasState(page)
  await moveWorkflow(page, 'a')
  await addNote(page, 'Draft group')
  const viewport = (await canvasState(page)).viewport
  await expect(page.getByRole('button', { name: 'Undo', exact: true })).toBeEnabled()
  await page.getByRole('button', { name: 'Undo', exact: true }).click()
  await expect(page.locator('.react-flow__node-note')).toHaveCount(0)
  await page.getByRole('button', { name: 'Undo', exact: true }).click()
  await expect.poll(async () => (await canvasState(page)).positions).toEqual(before.positions)
  expect((await canvasState(page)).viewport).toEqual(viewport)
  await saveChanges(page)
  expect(state.submissions).toEqual([])
  expect(state.errors).toEqual([])
})

test('notes can be saved before any workflows exist', async ({ page }) => {
  const state = await setup(page, 'POSTGRES', [])
  await addNote(page, 'Planned workflows', 'Yellow')
  await saveChanges(page)
  expect(state.layoutSubmissions[0].layout.positions).toEqual({})
  await page.reload()
  await expect(page.locator('.dependency-note-text')).toHaveText('Planned workflows')
  await saveChanges(page)
  expect(state.submissions).toEqual([])
  expect(state.errors).toEqual([])
})

test('a failed layout save reports saved rules and retries only the layout', async ({ page }) => {
  const state = await setup(page, 'POSTGRES')
  await connect(page, 'child', 'a')
  await page.getByRole('dialog').getByRole('button', { name: 'Add connection', exact: true }).click()
  state.rejectLayoutSave = true
  await expect(page.getByRole('alert')).toContainText('Layout unavailable')
  const draft = await canvasState(page)
  expect(state.submissions).toHaveLength(1)
  state.rejectLayoutSave = false
  await saveChanges(page)
  expect(state.submissions).toHaveLength(1)
  expect(state.layoutSubmissions).toHaveLength(1)
  expect(await canvasState(page)).toEqual(draft)
  expect(state.errors).toEqual([])
})

for (const source of ['SNOWFLAKE', 'POSTGRES']) {
  test(`moved positions persist across refreshes in ${source} without saving dependency rules`, async ({ page }) => {
    const state = await setup(page, source)
    const before = await canvasState(page)
    await moveWorkflow(page, 'a')
    await expect.poll(async () => (await canvasState(page)).positions.a).not.toEqual(before.positions.a)
    const moved = await canvasState(page)
    expect(moved.viewport).toEqual(before.viewport)
    expect(moved.positions.b).toEqual(before.positions.b)
    expect(moved.positions.child).toEqual(before.positions.child)
    await expect(page.getByRole('button', { name: 'Undo', exact: true })).toBeEnabled()
    await saveChanges(page)
    await page.reload()
    await expect(node(page, 'child')).toBeVisible()
    expect((await canvasState(page)).positions).toEqual(moved.positions)
    await saveChanges(page)
    await expect.poll(async () => (await canvasState(page)).positions).toEqual(moved.positions)
    expect(state.submissions).toEqual([])
    expect(state.errors).toEqual([])
  })
}

test('configuration sources retain separate saved layouts in the same browser', async ({ page }) => {
  await setup(page, 'POSTGRES')
  const initial = (await canvasState(page)).positions
  await moveWorkflow(page, 'a')
  await addNote(page, 'PostgreSQL workflows')
  const postgres = (await canvasState(page)).positions
  await saveChanges(page)
  expect(postgres).not.toEqual(initial)
  await setup(page, 'SNOWFLAKE')
  expect((await canvasState(page)).positions).toEqual(initial)
  await expect(page.locator('.dependency-note-text')).toHaveCount(0)
  await moveWorkflow(page, 'b', -50, 20)
  const snowflake = (await canvasState(page)).positions
  await saveChanges(page)
  await setup(page, 'POSTGRES')
  expect((await canvasState(page)).positions).toEqual(postgres)
  await expect(page.locator('.dependency-note-text')).toHaveText('PostgreSQL workflows')
  await setup(page, 'SNOWFLAKE')
  expect((await canvasState(page)).positions).toEqual(snowflake)
})

test('invalid saved positions fall back to automatic placement while valid positions are restored', async ({ page }) => {
  const state = await setup(page, 'POSTGRES')
  const initial = (await canvasState(page)).positions
  const key = 'kumoDependencyPositions:v1:POSTGRES'
  await page.evaluate(key => localStorage.setItem(key, '{invalid'), key)
  await page.reload()
  await expect(node(page, 'child')).toBeVisible()
  expect((await canvasState(page)).positions).toEqual(initial)
  await page.evaluate(key => localStorage.setItem(key, JSON.stringify({
    a: { x: -120, y: 240 }, b: { x: 'bad', y: 20 }, child: { x: 10, y: null }, obsolete: { x: 100, y: 200 }
  })), key)
  await page.reload()
  await expect(node(page, 'child')).toBeVisible()
  expect((await canvasState(page)).positions).toEqual({ ...initial, a: 'translate(-120px, 240px)' })
  await expect(page.locator('.dependency-canvas .react-flow__node')).toHaveCount(3)
  expect(state.errors).toEqual([])
})

test('unavailable browser layout storage does not prevent shared saves', async ({ page }) => {
  await page.addInitScript(() => {
    const original = Storage.prototype.setItem
    Storage.prototype.setItem = function (key, value) {
      if (key.startsWith('kumoDependencyPositions:')) throw new DOMException('Storage unavailable', 'QuotaExceededError')
      return original.call(this, key, value)
    }
  })
  const state = await setup(page)
  await expect(page.getByRole('alert')).toHaveCount(0)
  const before = (await canvasState(page)).positions
  await moveWorkflow(page, 'a')
  await expect.poll(async () => (await canvasState(page)).positions.a).not.toEqual(before.a)
  await saveChanges(page)
  expect(state.layoutSubmissions).toHaveLength(1)
  expect(state.submissions).toEqual([])
  expect(state.errors).toEqual([])
})

const navigationRows = [
  ...initialRows.map(row => row.id === 'child' ? { ...row, parentId: 'a', trigger: 'DEP' } : row),
  { ...base, id: 'child-b', workflowId: 'child', name: 'Child', parentId: 'b', trigger: 'DEP' },
  { ...base, id: 'grandchild', workflowId: 'grandchild', name: 'Grandchild', parentId: 'child', trigger: 'DEP' },
  { ...base, id: 'parallel', workflowId: 'parallel', name: 'Parallel branch', parentId: 'a', trigger: 'DEP' },
  { ...base, id: 'outside', workflowId: 'outside', name: 'Outside' },
  { ...base, id: 'outside-child', workflowId: 'outside-child', name: 'Outside child', parentId: 'outside', trigger: 'DEP' },
  { ...base, id: 'isolated', workflowId: 'isolated', name: 'Isolated' }
]
const visibleIds = page => page.locator('.dependency-canvas .react-flow__node').evaluateAll(nodes => nodes.map(node => node.dataset.id).sort())
async function showConnected(page, id) {
  await node(page, id).locator('.workflow-flow-group-icon').click({ button: 'right' })
  await page.getByRole('group', { name: /^Actions for / }).getByRole('button', { name: 'Show connected workflows', exact: true }).click()
}
async function canvasMenu(page) {
  await page.locator('.dependency-canvas .react-flow__pane').click({ button: 'right', position: { x: 12, y: 12 } })
  return page.getByRole('group', { name: 'Actions for canvas', exact: true })
}

async function addNote(page, text, color = 'Blue') {
  const menu = await canvasMenu(page)
  await menu.getByRole('button', { name: 'Add Note', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Add Note', exact: true })
  await dialog.getByRole('textbox', { name: 'Note text', exact: true }).fill(text)
  await dialog.getByRole('radio', { name: color, exact: true }).check()
  await dialog.getByRole('button', { name: 'Add Note', exact: true }).click()
  await expect(dialog).toHaveCount(0)
}

const noteShape = note => note.evaluate(element => ({ position: element.style.transform, width: element.style.width, height: element.style.height }))

for (const source of ['SNOWFLAKE', 'POSTGRES']) {
  test(`left and right dragging over a Note pan the worksheet and single clicks still select it in ${source}`, async ({ page }) => {
    const state = await setup(page, source)
    await createView(page, 'Note panning')
    await addToView(page, ['Parent A', 'Parent B', 'Child'])
    await addNote(page, 'Worksheet background note')
    await saveChanges(page)
    const note = page.locator('.react-flow__node-note')
    const shape = await noteShape(note)
    const positions = (await canvasState(page)).positions
    const viewport = () => page.locator('.dependency-canvas .react-flow__viewport').evaluate(element => {
      const matrix = new DOMMatrix(getComputedStyle(element).transform)
      return { x: matrix.e, y: matrix.f, zoom: matrix.a }
    })
    // Left drags pan from the background and text; the heading remains a move handle.
    const gestures = [
      { button: 'left', surface: 'background', dx: -40, dy: -25 },
      { button: 'left', surface: 'text', dx: 40, dy: 25 },
      { button: 'right', surface: 'background', dx: -40, dy: -25 },
      { button: 'right', surface: 'text', dx: 40, dy: 25 },
      { button: 'right', surface: 'heading', dx: -40, dy: -25 }
    ]
    for (const { button, surface, dx, dy } of gestures) {
      const target = surface === 'background' ? note : note.locator(`.dependency-note-${surface}`)
      const bounds = await target.boundingBox()
      const x = bounds.x + (surface === 'background' ? bounds.width / 2 : 25)
      const y = bounds.y + (surface === 'background' ? bounds.height - 25 : 12)
      const before = await viewport()
      await page.mouse.move(x, y)
      await page.mouse.down({ button })
      await page.mouse.move(x + dx, y + dy, { steps: 8 })
      await page.mouse.up({ button })
      await expect.poll(async () => (await viewport()).x).toBeCloseTo(before.x + dx, 0)
      const after = await viewport()
      expect(after.y).toBeCloseTo(before.y + dy, 0)
      expect(after.zoom).toBe(before.zoom)
      expect(await noteShape(note)).toEqual(shape)
      expect((await canvasState(page)).positions).toEqual(positions)
      await expect(page.getByRole('group', { name: /^Actions for / })).toHaveCount(0)
      await expect(page.getByRole('dialog')).toHaveCount(0)
      await saveChanges(page)
    }
    await page.locator('.dependency-canvas .react-flow__pane').click({ position: { x: 12, y: 12 } })
    await expect(note).not.toHaveClass(/selected/)
    const beforeClick = await viewport()
    const box = await note.boundingBox()
    await note.click({ position: { x: 15, y: box.height - 60 } })
    await expect(note).toHaveClass(/selected/)
    await expect(note).toBeFocused()
    expect(await viewport()).toEqual(beforeClick)
    await page.locator('.dependency-canvas .react-flow__pane').click({ position: { x: 12, y: 12 } })
    await note.locator('.dependency-note-text').click()
    await expect(note).toHaveClass(/selected/)
    await expect(note).toBeFocused()
    await expect(note.locator('.dependency-note-resize')).toBeVisible()
    expect(await viewport()).toEqual(beforeClick)
    await note.locator('.dependency-note-heading').click({ button: 'right', position: { x: 25, y: 12 } })
    await expect(page.getByRole('group', { name: 'Actions for Note', exact: true })).toBeVisible()
    await page.keyboard.press('Escape')
    expect(await noteShape(note)).toEqual(shape)
    expect(state.submissions).toEqual([])
    expect(state.errors).toEqual([])
  })
}

test('Add Note and Edit Note popups apply text and one of four colors only after confirmation', async ({ page }) => {
  const state = await setup(page, 'POSTGRES')
  await expect(page.getByRole('toolbar').getByRole('button', { name: /Note/ })).toHaveCount(0)
  const before = await canvasState(page)
  await (await canvasMenu(page)).getByRole('button', { name: 'Add Note', exact: true }).click()
  const create = page.getByRole('dialog', { name: 'Add Note', exact: true })
  await expect(create.getByRole('textbox', { name: 'Note text', exact: true })).toBeFocused()
  await expect(create.getByRole('button', { name: 'Add Note', exact: true })).toBeDisabled()
  await expect(create.getByRole('radio')).toHaveCount(4)
  for (const name of ['Green', 'Yellow', 'Blue', 'Red']) await expect(create.getByRole('radio', { name, exact: true })).toBeVisible()
  await expect(create.locator('input[type="color"]')).toHaveCount(0)
  await create.getByRole('textbox', { name: 'Note text', exact: true }).fill('Cancelled creation')
  await create.getByRole('radio', { name: 'Red', exact: true }).check()
  await create.getByRole('button', { name: 'Cancel', exact: true }).click()
  await expect(page.locator('.react-flow__node-note')).toHaveCount(0)
  expect(await canvasState(page)).toEqual(before)
  await addNote(page, 'Original group', 'Green')
  const note = page.locator('.react-flow__node-note')
  const shape = await noteShape(note)
  await expect(note.locator('.dependency-note-text')).toHaveCSS('font-size', '18px')
  await expect(note.locator('.dependency-note-text')).toHaveCSS('background-color', 'rgba(0, 0, 0, 0)')
  await note.locator('.dependency-note-heading').click({ button: 'right', position: { x: 15, y: 12 } })
  await page.getByRole('group', { name: 'Actions for Note', exact: true }).getByRole('button', { name: 'Edit Note', exact: true }).click()
  const edit = page.getByRole('dialog', { name: 'Edit Note', exact: true })
  await expect(edit.getByRole('textbox', { name: 'Note text', exact: true })).toHaveValue('Original group')
  await expect(edit.getByRole('radio', { name: 'Green', exact: true })).toBeChecked()
  await edit.getByRole('textbox', { name: 'Note text', exact: true }).fill('Cancelled edit')
  await edit.getByRole('radio', { name: 'Red', exact: true }).check()
  await page.keyboard.press('Escape')
  await expect(note.locator('.dependency-note-text')).toHaveText('Original group')
  expect(await noteShape(note)).toEqual(shape)
  const viewport = (await canvasState(page)).viewport
  await note.locator('.dependency-note-text').dblclick()
  await expect(edit).toBeVisible()
  await page.keyboard.press('Escape')
  expect((await canvasState(page)).viewport).toEqual(viewport)
  for (const color of ['Yellow', 'Blue', 'Red', 'Green']) {
    await note.getByRole('button', { name: 'Edit Note', exact: true }).click()
    await edit.getByRole('textbox', { name: 'Note text', exact: true }).fill(`${color} group\nDaily workflows`)
    await edit.getByRole('radio', { name: color, exact: true }).check()
    if (color === 'Yellow') await page.screenshot({ path: test.info().outputPath('dependency-note-editor.png'), fullPage: true })
    await edit.getByRole('button', { name: 'Save Note', exact: true }).click()
    await expect(note.locator('.dependency-note-text')).toHaveText(`${color} group\nDaily workflows`)
    expect(await noteShape(note)).toEqual(shape)
    await saveChanges(page)
    await page.reload()
    await expect(note).toBeVisible()
    await expect(note.locator('.dependency-note-text')).toHaveText(`${color} group\nDaily workflows`)
    await note.getByRole('button', { name: 'Edit Note', exact: true }).click()
    await expect(edit.getByRole('radio', { name: color, exact: true })).toBeChecked()
    await edit.getByRole('button', { name: 'Cancel', exact: true }).click()
  }
  await saveChanges(page)
  expect(state.submissions).toEqual([])
  expect(state.errors).toEqual([])
})

for (const source of ['SNOWFLAKE', 'POSTGRES']) {
  test(`Note boxes support text, color, move, resize and persistent removal in ${source}`, async ({ page }) => {
    const state = await setup(page, source)
    const before = await canvasState(page)
    await addNote(page, 'Finance workflows\nDaily loading', 'Yellow')
    const note = page.locator('.react-flow__node-note')
    await expect(note).toBeVisible()
    const viewport = (await canvasState(page)).viewport
    const original = await noteShape(note)
    await expect(note.locator('.react-flow__resize-control')).toHaveCount(1)
    await expect(note.getByText('Drag to move', { exact: true })).toBeVisible()
    const corner = await note.locator('.react-flow__resize-control.handle.bottom.right').boundingBox()
    await page.mouse.move(corner.x + corner.width / 2, corner.y + corner.height / 2)
    await page.mouse.down()
    await page.mouse.move(corner.x + corner.width / 2 + 55, corner.y + corner.height / 2 + 40, { steps: 8 })
    await page.mouse.up()
    await expect.poll(async () => (await noteShape(note)).width).not.toEqual(original.width)
    const resized = await noteShape(note)
    expect(resized.position).toEqual(original.position)
    expect(parseFloat(resized.height)).toBeGreaterThan(parseFloat(original.height))
    const heading = await note.locator('.dependency-note-heading').boundingBox()
    await page.mouse.move(heading.x + 25, heading.y + 12)
    await page.mouse.down()
    await page.mouse.move(heading.x + 50, heading.y + 32, { steps: 8 })
    await page.mouse.up()
    await expect.poll(async () => (await noteShape(note)).position).not.toEqual(original.position)
    const shape = await noteShape(note)
    const after = await canvasState(page)
    expect(after.viewport).toEqual(viewport)
    for (const [id, position] of Object.entries(before.positions)) expect(after.positions[id]).toEqual(position)
    await saveChanges(page)
    await page.reload()
    await expect(note).toBeVisible()
    expect(await noteShape(note)).toEqual(shape)
    await expect(note.locator('.react-flow__resize-control')).toHaveCount(0)
    await note.locator('.dependency-note-heading').click({ position: { x: 25, y: 12 } })
    await expect(note.locator('.react-flow__resize-control')).toHaveCount(1)
    await node(page, 'a').locator('.workflow-flow-group-icon').click()
    await expect(note.locator('.react-flow__resize-control')).toHaveCount(0)
    await page.getByRole('region', { name: 'Details for Parent A', exact: true }).getByRole('button', { name: 'Close details', exact: true }).click()
    const canvas = await page.locator('.dependency-canvas').boundingBox()
    for (const card of await page.locator('.dependency-canvas .react-flow__node-workflow').all()) {
      const bounds = await card.boundingBox()
      expect(bounds.y).toBeGreaterThanOrEqual(canvas.y)
      expect(bounds.y + bounds.height).toBeLessThanOrEqual(canvas.y + canvas.height)
    }
    await expect(note.locator('.dependency-note-text')).toHaveText('Finance workflows\nDaily loading')
    await note.getByRole('button', { name: 'Edit Note', exact: true }).click()
    await expect(page.getByRole('dialog', { name: 'Edit Note', exact: true }).getByRole('radio', { name: 'Yellow', exact: true })).toBeChecked()
    await page.keyboard.press('Escape')
    await page.screenshot({ path: test.info().outputPath(`dependency-note-${source}.png`), fullPage: true })
    await note.getByRole('button', { name: 'Delete Note', exact: true }).click()
    await expect(note).toHaveCount(0)
    await saveChanges(page)
    await page.reload()
    await expect(node(page, 'child')).toBeVisible()
    await expect(note).toHaveCount(0)
    expect(state.submissions).toEqual([])
    expect(state.errors).toEqual([])
  })
}

test('Notes stay behind workflows and lines, survive rule changes, and cannot become dependencies', async ({ page }) => {
  const state = await setup(page, 'POSTGRES')
  await addNote(page, 'Loading group')
  await saveChanges(page)
  const note = page.locator('.react-flow__node-note')
  const before = await noteShape(note)
  await connect(page, 'child', 'a', true)
  await page.getByRole('dialog').getByRole('button', { name: 'Add connection', exact: true }).click()
  expect(await noteShape(note)).toEqual(before)
  expect(await note.evaluate(element => +element.style.zIndex)).toBeLessThan(await node(page, 'a').evaluate(element => +element.style.zIndex))
  expect(await note.evaluate(element => +element.style.zIndex)).toBeLessThan(await page.locator('.react-flow__edge').evaluate(element => +element.closest('svg').style.zIndex))
  expect(await noteShape(note)).toEqual(before)
  await editConnection(page)
  await page.getByRole('dialog').getByRole('combobox', { name: 'Child condition', exact: true }).selectOption('OnError')
  await page.getByRole('dialog').getByRole('button', { name: 'Apply rules', exact: true }).click()
  expect(await noteShape(note)).toEqual(before)
  while (await page.locator('.react-flow__edge').count()) {
    await page.getByRole('button', { name: 'Undo', exact: true }).click()
    await saveChanges(page)
  }
  expect(await noteShape(note)).toEqual(before)
  const snapshot = await noteShape(note)
  const savedRules = structuredClone(state.submissions)
  await note.getByRole('button', { name: 'Edit Note', exact: true }).click()
  await page.getByRole('dialog', { name: 'Edit Note', exact: true }).getByRole('textbox', { name: 'Note text', exact: true }).focus()
  await page.keyboard.press('ArrowRight')
  expect(await noteShape(note)).toEqual(snapshot)
  await page.keyboard.press('Escape')
  const from = await node(page, 'a').locator('[data-handleid="out-output"]').boundingBox()
  const box = await note.boundingBox()
  await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2)
  await page.mouse.down()
  await page.mouse.move(box.x + 15, box.y + box.height - 15, { steps: 15 })
  await page.mouse.up()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.locator('.react-flow__edge')).toHaveCount(0)
  expect(state.submissions).toEqual(savedRules)
  expect(state.errors).toEqual([])
})

test('invalid saved Notes are ignored without losing valid Notes or workflow positions', async ({ page }) => {
  const state = await setup(page, 'POSTGRES')
  const before = (await canvasState(page)).positions
  await page.evaluate(() => localStorage.setItem('kumoDependencyPositions:v1:POSTGRES:notes', JSON.stringify([
    null, { id: 'invalid' }, { id: 'note:broken', position: { x: 0, y: 0 }, width: -5, height: 200, text: 'Broken', color: '#ffffff' },
    { id: 'note:restored', position: { x: -40, y: -70 }, width: 450, height: 400, text: 'Restored note', color: '#7ba7e1' }
  ])))
  await page.reload()
  const note = page.locator('.react-flow__node-note')
  await expect(note).toHaveCount(1)
  await expect(note.locator('.dependency-note-text')).toHaveText('Restored note')
  const after = (await canvasState(page)).positions
  for (const [id, position] of Object.entries(before)) expect(after[id]).toEqual(position)
  expect(state.errors).toEqual([])
})

test('search previews matching names and supports mouse and keyboard selection without editing dependencies', async ({ page }) => {
  const state = await setup(page)
  const input = page.getByRole('combobox', { name: 'Search dependency canvas' })
  const before = await canvasState(page)
  await input.fill('pArEnT')
  const list = page.getByRole('listbox', { name: 'Matching workflows' })
  await expect(list.getByRole('option')).toHaveText(['Parent A', 'Parent B'])
  await expect(page.locator('.dependency-canvas .react-flow__node')).toHaveCount(3)
  await input.press('ArrowDown')
  await expect(list.getByRole('option', { name: 'Parent A', exact: true })).toHaveAttribute('aria-selected', 'true')
  await input.press('ArrowUp')
  await expect(list.getByRole('option', { name: 'Parent B', exact: true })).toHaveAttribute('aria-selected', 'true')
  await input.press('Enter')
  await expect(input).toHaveValue('Parent B')
  await expect(input).toHaveAttribute('aria-expanded', 'false')
  await expect(node(page, 'b')).toHaveClass(/selected/)
  const canvas = await page.locator('.dependency-canvas').boundingBox(), card = await node(page, 'b').boundingBox()
  expect(card.x + card.width / 2).toBeCloseTo(canvas.x + canvas.width / 2, 0)
  expect(card.y + card.height / 2).toBeCloseTo(canvas.y + canvas.height / 2, 0)
  const after = await canvasState(page)
  expect(after.positions).toEqual(before.positions)
  expect(after.viewport.match(/scale\([^)]+\)/)[0]).toEqual(before.viewport.match(/scale\([^)]+\)/)[0])
  await input.fill('Parent A')
  await list.getByRole('option', { name: 'Parent A', exact: true }).click()
  await expect(node(page, 'a')).toHaveClass(/selected/)
  await expect(input).toHaveAttribute('aria-expanded', 'false')
  await input.fill('No such workflow')
  await expect(list).toContainText('No workflows found')
  await input.press('Escape')
  await expect(list).toHaveCount(0)
  await saveChanges(page)
  expect(state.submissions).toEqual([])
  expect(state.errors).toEqual([])
})

test('right-click scopes both directions including parallel paths and restores all workflows from the background', async ({ page }) => {
  const state = await setup(page, 'POSTGRES', navigationRows)
  const before = await canvasState(page)
  await node(page, 'child').locator('.workflow-flow-group-icon').click({ button: 'right' })
  const workflowMenu = page.getByRole('group', { name: 'Actions for Child', exact: true })
  await expect(workflowMenu).toHaveClass('om-action-options')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(workflowMenu.getByRole('button', { name: 'Show connected workflows', exact: true })).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(workflowMenu).toHaveCount(0)
  expect(await canvasState(page)).toEqual(before)
  await showConnected(page, 'child')
  await expect.poll(() => visibleIds(page)).toEqual(['a', 'b', 'child', 'grandchild', 'parallel'])
  await expect(page.locator('.react-flow__edge')).toHaveCount(4)
  for (const [id, location] of Object.entries((await canvasState(page)).positions)) expect(location).toEqual(before.positions[id])
  const scoped = await canvasState(page)
  const menu = await canvasMenu(page)
  await expect(menu).toBeVisible()
  await page.getByRole('heading', { name: 'Dependency configuration', exact: true }).click()
  await expect(menu).toHaveCount(0)
  expect(await canvasState(page)).toEqual(scoped)
  await canvasMenu(page)
  await page.getByRole('group', { name: 'Actions for canvas', exact: true }).getByRole('button', { name: 'Show all workflows', exact: true }).click()
  await expect.poll(() => visibleIds(page)).toEqual(['a', 'b', 'child', 'grandchild', 'isolated', 'outside', 'outside-child', 'parallel'])
  await expect(page.locator('.react-flow__edge')).toHaveCount(5)
  expect((await canvasState(page)).positions).toEqual(before.positions)
  await saveChanges(page)
  expect(state.submissions).toEqual([])
  expect(state.errors).toEqual([])
  await page.screenshot({ path: test.info().outputPath('dependency-connected-context.png'), fullPage: true })
})

test('search can leave a focused group and isolated workflows can return to the complete graph', async ({ page }) => {
  const state = await setup(page, 'POSTGRES', navigationRows)
  await showConnected(page, 'child')
  await expect(page.locator('.dependency-canvas .react-flow__node')).toHaveCount(5)
  const input = page.getByRole('combobox', { name: 'Search dependency canvas' })
  await input.fill('Outside')
  await expect(page.getByRole('listbox').getByRole('option')).toHaveText(['Outside', 'Outside child'])
  await page.getByRole('option', { name: 'Outside', exact: true }).click()
  await expect(page.locator('.dependency-canvas .react-flow__node')).toHaveCount(8)
  await expect(node(page, 'outside')).toHaveClass(/selected/)
  // Fit the whole graph to make the unrelated isolated card reachable by mouse.
  await page.getByRole('button', { name: 'Fit View', exact: true }).click()
  await showConnected(page, 'isolated')
  await expect.poll(() => visibleIds(page)).toEqual(['isolated'])
  await expect(page.locator('.react-flow__edge')).toHaveCount(0)
  await expect(input).toHaveValue('')
  await canvasMenu(page)
  await page.getByRole('group', { name: 'Actions for canvas', exact: true }).getByRole('button', { name: 'Show all workflows', exact: true }).click()
  await expect(page.locator('.dependency-canvas .react-flow__node')).toHaveCount(8)
  await saveChanges(page)
  expect(state.errors).toEqual([])
})

test('focused visibility follows draft connection changes without moving or zooming the graph', async ({ page }) => {
  const state = await setup(page, 'POSTGRES', navigationRows)
  await showConnected(page, 'child')
  await expect(page.locator('.dependency-canvas .react-flow__node')).toHaveCount(5)
  const before = await canvasState(page)
  await editConnection(page, 'child-b')
  await page.getByRole('dialog').getByRole('button', { name: 'Remove connection', exact: true }).click()
  await expect.poll(() => visibleIds(page)).toEqual(['a', 'child', 'grandchild', 'parallel'])
  expect((await canvasState(page)).viewport).toEqual(before.viewport)
  for (const [id, location] of Object.entries((await canvasState(page)).positions)) expect(location).toEqual(before.positions[id])
  await page.getByRole('button', { name: 'Undo', exact: true }).click()
  await expect.poll(() => visibleIds(page)).toEqual(['a', 'b', 'child', 'grandchild', 'parallel'])
  expect(await canvasState(page)).toEqual(before)
  expect(state.submissions).toEqual([])
  expect(state.errors).toEqual([])
})

for (const source of ['POSTGRES', 'SNOWFLAKE']) {
  test(`background right-click tolerates small pointer movement in ${source}`, async ({ page }) => {
    const state = await setup(page, source)
    const pane = await page.locator('.dependency-canvas .react-flow__pane').boundingBox()
    await page.mouse.move(pane.x + 30, pane.y + 30)
    await page.mouse.down({ button: 'right' })
    await page.mouse.move(pane.x + 32, pane.y + 31, { steps: 2 })
    await page.mouse.up({ button: 'right' })
    const menu = page.getByRole('group', { name: 'Actions for canvas', exact: true })
    await expect(menu).toBeVisible()
    await menu.getByRole('button', { name: 'Add Note', exact: true }).click()
    await expect(page.getByRole('dialog', { name: 'Add Note', exact: true })).toBeVisible()
    await page.keyboard.press('Escape')
    expect(state.errors).toEqual([])
  })
}

test('right-dragging the background pans without opening a popup and the next right-click works', async ({ page }) => {
  const state = await setup(page, 'POSTGRES')
  const pane = await page.locator('.dependency-canvas .react-flow__pane').boundingBox()
  const before = await canvasState(page)
  const menu = page.getByRole('group', { name: 'Actions for canvas', exact: true })
  for (const returnToStart of [false, true]) {
    await page.mouse.move(pane.x + 30, pane.y + 30)
    await page.mouse.down({ button: 'right' })
    await page.mouse.move(pane.x + 100, pane.y + 60, { steps: 6 })
    if (returnToStart) await page.mouse.move(pane.x + 30, pane.y + 30, { steps: 6 })
    await page.mouse.up({ button: 'right' })
    await expect(menu).toHaveCount(0)
  }
  const after = await canvasState(page)
  expect(after.viewport).not.toEqual(before.viewport)
  expect(after.positions).toEqual(before.positions)
  await canvasMenu(page)
  await expect(menu).toBeVisible()
  expect(state.errors).toEqual([])
})

test('Actions popup stays inside the viewport and dismisses without changing the graph', async ({ page }) => {
  const state = await setup(page)
  const before = await canvasState(page)
  const pane = page.locator('.dependency-canvas .react-flow__pane')
  const bounds = await pane.boundingBox()
  await pane.click({ button: 'right', position: { x: bounds.width - 6, y: bounds.height - 6 }, force: true })
  const menu = page.getByRole('group', { name: 'Actions for canvas', exact: true })
  await expect(menu).toBeVisible()
  const box = await menu.boundingBox(), viewport = page.viewportSize()
  expect(box.x).toBeGreaterThanOrEqual(8)
  expect(box.y).toBeGreaterThanOrEqual(8)
  expect(box.x + box.width).toBeLessThanOrEqual(viewport.width - 8)
  expect(box.y + box.height).toBeLessThanOrEqual(viewport.height - 8)
  await page.screenshot({ path: test.info().outputPath('dependency-actions-popup.png'), fullPage: true })
  await page.keyboard.press('Escape')
  await expect(menu).toHaveCount(0)
  expect(await canvasState(page)).toEqual(before)
  await canvasMenu(page)
  await page.setViewportSize({ width: 1400, height: 1000 })
  await expect(menu).toHaveCount(0)
  expect(state.submissions).toEqual([])
  expect(state.errors).toEqual([])
})

test('history opens above the full-height canvas without changing its layout or viewport', async ({ page }) => {
  const state = await setup(page, 'POSTGRES')
  const toolbar = page.getByRole('toolbar', { name: 'Dependency configuration actions' })
  const buttons = await Promise.all(['Configuration history', 'Undo'].map(name => toolbar.getByRole('button', { name, exact: true }).boundingBox()))
  expect(new Set(buttons.map(box => Math.round(box.y))).size).toBe(1)
  const canvas = await page.locator('.dependency-canvas').boundingBox()
  const tabs = await page.getByRole('tablist', { name: 'Dependency worksheets', exact: true }).boundingBox()
  expect(tabs.y).toBeGreaterThan(buttons[0].y)
  expect(canvas.y).toBeGreaterThanOrEqual(tabs.y + tabs.height)
  expect(canvas.y).toBeLessThan(240)
  expect(canvas.height).toBeGreaterThan(800)
  expect(canvas.y + canvas.height).toBeLessThanOrEqual(1120)
  const before = await canvasState(page)
  await toolbar.getByRole('button', { name: 'Configuration history', exact: true }).click()
  await expect(page.getByRole('dialog')).toContainText('Revision 1')
  await expect(page.getByRole('dialog')).toContainText('Tester')
  await page.keyboard.press('Escape')
  expect(await canvasState(page)).toEqual(before)
  await page.screenshot({ path: test.info().outputPath('dependency-workspace-desktop.png'), fullPage: true })
  await page.setViewportSize({ width: 390, height: 844 })
  await page.reload()
  await expect(page.locator('.dependency-canvas')).toBeVisible()
  await expect(node(page, 'child')).toBeVisible()
  const mobileCanvas = await page.locator('.dependency-canvas').boundingBox()
  expect(mobileCanvas.height).toBeGreaterThan(450)
  expect(mobileCanvas.y + mobileCanvas.height).toBeLessThanOrEqual(844)
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
  await page.screenshot({ path: test.info().outputPath('dependency-workspace-mobile.png'), fullPage: true })
  await addNote(page, 'Mobile note')
  const note = await page.locator('.react-flow__node-note').boundingBox()
  expect(note.x).toBeGreaterThanOrEqual(mobileCanvas.x)
  expect(note.x + note.width).toBeLessThanOrEqual(mobileCanvas.x + mobileCanvas.width)
  expect(note.y).toBeGreaterThanOrEqual(mobileCanvas.y)
  expect(note.y + note.height).toBeLessThanOrEqual(mobileCanvas.y + mobileCanvas.height)
  await page.locator('.react-flow__node-note .dependency-note-resize').click({ trial: true })
  await page.screenshot({ path: test.info().outputPath('dependency-note-mobile.png'), fullPage: true })
  expect(state.errors).toEqual([])
})

for (const source of ['SNOWFLAKE', 'POSTGRES']) {
  test(`dragging a connection opens rules and saves a shared draft to ${source}`, async ({ page }) => {
    const state = await setup(page, source)
    const canvas = await page.locator('.dependency-canvas').boundingBox()
    await page.mouse.move(canvas.x + 30, canvas.y + 50)
    await page.mouse.down()
    await page.mouse.move(canvas.x + 90, canvas.y + 25, { steps: 6 })
    await page.mouse.up()
    const before = await canvasState(page)
    await connect(page, 'child', 'a', source === 'POSTGRES')
    const dialog = page.getByRole('dialog', { name: 'Add connection · Child', exact: true })
    await expect(dialog.getByLabel('Parent workflow', { exact: true })).toHaveCount(0)
    await expect(dialog.getByLabel('Trigger', { exact: true })).toHaveCount(0)
    await expect(dialog.getByLabel('Allow', { exact: true })).toHaveCount(0)
    await expect(dialog.locator('.od-relationship')).toHaveText('ParentParent A→ ChildChild')
    await expect(dialog.getByRole('combobox', { name: 'Child condition' })).toHaveValue('OnSuccess')
    await dialog.getByRole('combobox', { name: 'Child condition' }).selectOption('OnSuccessOrWarning')
    if (source === 'SNOWFLAKE') await dialog.getByLabel('SQL condition', { exact: true }).fill('SELECT TRUE')
    if (source === 'SNOWFLAKE') await page.screenshot({ path: test.info().outputPath('parent-rules-dialog.png'), fullPage: true })
    await dialog.getByRole('button', { name: 'Add connection', exact: true }).click()
    await expect.poll(() => canvasState(page)).toEqual(before)
    const placedPositions = (await canvasState(page)).positions
    await expect(page.locator('.react-flow__edge')).toHaveCount(1)
    await expect(page.locator('.react-flow__edge')).toHaveClass(/react-flow__edge-straight/)
    await expect(page.getByRole('button', { name: 'Undo', exact: true })).toBeEnabled()
    expect(state.submissions).toEqual([])

    await saveChanges(page)
    expect(state.submissions).toHaveLength(1)
    expect(state.submissions[0]).toMatchObject({ revision: 'r0' })
    expect(state.submissions[0].rows.find(row => row.id === 'child')).toMatchObject({ parentId: 'a', trigger: 'DEP', allow: true, success: true, warning: true, error: false, parentMustBeNewer: true })
    expect(state.submissions[0].rows.filter(row => row.jobId)).toEqual([initialRows[3]])
    await page.reload()

    await expect(page.locator('.react-flow__edge')).toHaveCount(1)
    expect((await canvasState(page)).positions).toEqual(placedPositions)
    expect(state.errors).toEqual([])
  })
}

test('connection position persistence can be retried without saving the rules twice', async ({ page }) => {
  const state = await setup(page, 'POSTGRES')
  const before = (await canvasState(page)).positions
  state.rejectLayoutSave = true
  await connect(page, 'child', 'a')
  await page.getByRole('dialog').getByRole('button', { name: 'Add connection', exact: true }).click()
  await expect(page.getByRole('alert')).toContainText('Layout unavailable')
  await expect(page.getByRole('button', { name: 'Undo', exact: true })).toBeEnabled()
  state.rejectLayoutSave = false
  await saveChanges(page)
  expect(state.submissions).toHaveLength(1)
  expect(state.layoutSubmissions).toHaveLength(1)
  await page.reload()
  await expect(page.locator('.react-flow__edge')).toHaveCount(1)
  expect((await canvasState(page)).positions).toEqual(before)
  expect(state.errors).toEqual([])
})

test('cancel restores the card and connections can be edited, removed and undone', async ({ page }) => {
  const state = await setup(page)
  const before = await position(node(page, 'child'))
  await connect(page, 'child', 'a')
  await page.getByRole('dialog').getByRole('button', { name: 'Cancel', exact: true }).click()
  expect(await position(node(page, 'child'))).toEqual(before)
  await expect(page.locator('.react-flow__edge')).toHaveCount(0)
  await saveChanges(page)
  await connect(page, 'child', 'a')
  await page.getByRole('dialog').getByRole('button', { name: 'Add connection', exact: true }).click()
  const handle = await node(page, 'child').locator('.workflow-flow-group-icon').boundingBox()
  await page.mouse.move(handle.x + handle.width / 2, handle.y + handle.height / 2)
  await page.mouse.down()
  await page.mouse.move(handle.x + handle.width / 2 + 40, handle.y + handle.height / 2 + 25, { steps: 8 })
  await page.mouse.up()
  const manual = await position(node(page, 'child'))
  const edge = page.locator('.react-flow__edge').first()
  await edge.focus()
  await page.keyboard.press('Enter')
  const dialog = page.getByRole('dialog', { name: 'Connection rules · Child', exact: true })
  await expect(dialog.getByLabel('Allow', { exact: true })).toHaveCount(0)
  await dialog.getByRole('combobox', { name: 'Child condition' }).selectOption('OnError')
  await dialog.getByRole('button', { name: 'Apply rules', exact: true }).click()
  await expect(edge).toHaveAttribute('aria-label', /error: accept/)
  await expect(edge.locator('.react-flow__edge-textwrapper')).toHaveCount(0)
  expect(await position(node(page, 'child'))).toEqual(manual)
  await saveChanges(page)
  expect(state.submissions[0].rows.find(row => row.id === 'child')).toMatchObject({ trigger: 'DEP', allow: true, success: false, error: true })
  await edge.focus()
  await page.keyboard.press('Enter')
  const beforeRemoval = await canvasState(page)
  await page.getByRole('dialog').getByRole('button', { name: 'Remove connection', exact: true }).click()
  await expect(edge).toHaveCount(0)
  await expect.poll(() => canvasState(page)).toEqual(beforeRemoval)
  await page.getByRole('button', { name: 'Undo', exact: true }).click()
  await expect(edge).toHaveCount(1)
  await expect.poll(async () => (await canvasState(page)).positions).toEqual(beforeRemoval.positions)
  expect((await canvasState(page)).viewport).toEqual(beforeRemoval.viewport)
  await expect(edge).toHaveAttribute('aria-label', /error: accept/)
  await saveChanges(page)
  expect(state.errors).toEqual([])
})

test('duplicates and cycles are rejected; multiple parents and failed saves retain a valid draft', async ({ page }) => {
  const state = await setup(page)
  state.rejectSave = true
  await connect(page, 'child', 'a')
  await page.getByRole('dialog').getByRole('button', { name: 'Add connection', exact: true }).click()
  await connect(page, 'child', 'a')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.locator('.dependency-canvas-feedback').filter({ hasText: 'already exists' })).toBeVisible()
  await page.getByRole('button', { name: 'Fit View', exact: true }).click()
  await connect(page, 'a', 'child')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.locator('.dependency-canvas-feedback').filter({ hasText: 'cycle' })).toBeVisible()
  await connect(page, 'child', 'b')
  const dialog = page.getByRole('dialog')
  await expect(dialog.locator('.od-parent-summary')).toContainText('Parent A')
  await expect(dialog.locator('.od-relationship')).toHaveText('ParentParent B→ ChildChild')
  await dialog.getByRole('button', { name: 'Add connection', exact: true }).click()
  await expect(page.locator('.react-flow__edge')).toHaveCount(2)
  state.rejectSave = true
  await expect(page.getByRole('alert').filter({ hasText: 'Configuration unavailable' })).toBeVisible()
  await expect(page.locator('.react-flow__edge')).toHaveCount(2)
  state.rejectSave = false
  await saveChanges(page)
  expect(state.submissions[0].rows.filter(row => !row.jobId && row.workflowId === 'child')).toHaveLength(2)
  expect(state.errors).toEqual([])
  await page.screenshot({ path: test.info().outputPath('dependency-canvas.png'), fullPage: true })
})

test('new connections preserve child, sibling and viewport positions', async ({ page }) => {
  const state = await setup(page)
  const before = await canvasState(page)
  await connect(page, 'b', 'a')
  await page.getByRole('dialog').getByRole('button', { name: 'Add connection', exact: true }).click()
  await expect.poll(() => canvasState(page)).toEqual(before)
  const withSibling = await canvasState(page)
  await connect(page, 'child', 'a')
  await page.getByRole('dialog').getByRole('button', { name: 'Add connection', exact: true }).click()
  await expect.poll(() => canvasState(page)).toEqual(withSibling)
  expect(state.submissions).toEqual([])
  expect(state.errors).toEqual([])
})

test('the drawn line fixes the parent and new connections use DEP with Allow enabled', async ({ page }) => {
  const state = await setup(page, 'SNOWFLAKE', initialRows.map(row => row.id === 'child' ? { ...row, allow: false, trigger: 'RUNNER' } : row))
  const before = await canvasState(page)
  await connect(page, 'child', 'b')
  const dialog = page.getByRole('dialog', { name: 'Add connection · Child', exact: true })
  await expect(dialog.locator('.od-relationship')).toHaveText('ParentParent B→ ChildChild')
  await expect(dialog.getByLabel('Parent workflow', { exact: true })).toHaveCount(0)
  await expect(dialog.getByLabel('Trigger', { exact: true })).toHaveCount(0)
  await expect(dialog.getByLabel('Allow', { exact: true })).toHaveCount(0)
  await dialog.getByRole('button', { name: 'Add connection', exact: true }).click()
  await expect.poll(() => canvasState(page)).toEqual(before)
  await saveChanges(page)
  expect(state.submissions[0].rows.find(row => row.id === 'child')).toMatchObject({ parentId: 'b', trigger: 'DEP', allow: true })
})

for (const source of ['SNOWFLAKE', 'POSTGRES']) {
  for (const [outcome, flags, color] of [
    ['unconditional', { success: null, warning: null, error: null }, 'rgb(154, 156, 165)'],
    ['failure', { success: false, warning: false, error: true }, 'rgb(205, 83, 98)']
  ]) {
    test(`one centred output dot opens rules and saves ${outcome} conditions to ${source}`, async ({ page }) => {
      const state = await setup(page, source, initialRows, null, { monitorRows: [{ WORKFLOW_ID: 'a', source,
        run: { status: 'FAILED' }, lastResult: { status: 'FAILED' }, planning: { status: 'NO PLAN' } }] })
      await expect(node(page, 'a').locator('.source')).toHaveCount(1)
      const output = node(page, 'a').getByRole('button', { name: 'Dependency output for Parent A', exact: true })
      await expect(output).toHaveCSS('background-color', 'rgb(166, 189, 216)')
      await expect(output).toHaveCSS('width', '18px')
      await expect(output).toHaveCSS('height', '18px')
      const dot = await output.boundingBox()
      const badge = await node(page, 'a').getByRole('img', { name: 'Failed run', exact: true }).boundingBox()
      expect(dot.y + dot.height).toBeLessThan(badge.y)
      expect(await output.evaluate(element => {
        const box = element.getBoundingClientRect()
        return document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2) === element
      })).toBe(true)
      const before = await canvasState(page)
      await connect(page, 'child', 'a')
      const dialog = page.getByRole('dialog')
      await expect(dialog.getByRole('combobox', { name: 'Child condition' })).toHaveValue('OnSuccess')
      await dialog.getByRole('combobox', { name: 'Child condition' }).selectOption(outcome === 'failure' ? 'OnError' : 'Unconditional')
      expect(await canvasState(page)).toEqual(before)
      await dialog.getByRole('button', { name: 'Add connection', exact: true }).click()
      await expect.poll(() => canvasState(page)).toEqual(before)
      const edge = page.locator('.react-flow__edge')
      await expect(edge).toHaveCount(1)
      const path = edge.locator('.react-flow__edge-path')
      await expect(path).toHaveCSS('stroke', outcome === 'unconditional' ? 'rgb(154, 156, 165)' : color)
      await expect(path).toHaveCSS('stroke-width', '4px')
      await expect(path).toHaveAttribute('marker-mid', /url\(/)
      await expect(path).toHaveCSS('marker-end', 'none')
      const geometry = await path.evaluate(element => {
        const [startX, startY, middleX, middleY, endX, endY] = element.getAttribute('d').match(/-?\d+(?:\.\d+)?/g).map(Number)
        return { startX, startY, middleX, middleY, endX, endY }
      })
      expect(geometry.middleX).toBeCloseTo((geometry.startX + geometry.endX) / 2)
      expect(geometry.middleY).toBeCloseTo((geometry.startY + geometry.endY) / 2)
      await expect(node(page, 'a').locator('.dependency-workflow-tile')).toHaveCSS('border-left-color', 'rgb(100, 113, 138)')
      await expect(node(page, 'a').locator('.dependency-workflow-tile')).toHaveCSS('background-color', 'rgb(43, 50, 64)')
      if (source === 'POSTGRES' && outcome === 'unconditional') await page.screenshot({ path: test.info().outputPath('dependency-midpoint-arrow.png'), fullPage: true })
      await saveChanges(page)
      await saveChanges(page)
      expect(state.submissions[0].rows.find(row => row.id === 'child')).toMatchObject({ parentId: 'a', trigger: 'DEP', allow: true, ...flags })
      expect(state.errors).toEqual([])
    })
  }
}

test('moving an object over another object does not create a dependency', async ({ page }) => {
  const state = await setup(page)
  const from = await node(page, 'child').locator('.workflow-flow-group-icon').boundingBox()
  const to = await node(page, 'a').locator('.workflow-flow-group-icon').boundingBox()
  await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2)
  await page.mouse.down()
  await page.mouse.move(to.x + to.width / 2, to.y + to.height / 2, { steps: 20 })
  await page.mouse.up()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.locator('.react-flow__edge')).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Undo', exact: true })).toBeEnabled()
  expect(state.submissions).toEqual([])
  expect(state.errors).toEqual([])
})

for (const source of ['SNOWFLAKE', 'POSTGRES']) {
  test(`all five conditions save from the dialog and share the centred canvas dot in ${source}`, async ({ page }) => {
    const state = await setup(page, source, initialRows.map(row => row.id === 'child' ? {
      ...row, parentId: 'a', trigger: 'DEP', success: null, warning: true, error: false, parentMustBeNewer: true
    } : row))

    await editConnection(page)
    const select = page.getByRole('dialog').getByRole('combobox', { name: 'Child condition', exact: true })
    await expect(select).toHaveValue('OnSuccessOrWarning')
    await page.getByRole('dialog').getByRole('button', { name: 'Cancel', exact: true }).click()
    await saveChanges(page)
    for (const [value, flags] of [
      ['OnSuccess', { success: true, warning: false, error: false }],
      ['OnSuccessOrWarning', { success: true, warning: true, error: false }],
      ['OnError', { success: false, warning: false, error: true }],
      ['OnErrorOrWarning', { success: false, warning: true, error: true }],
      ['Unconditional', { success: null, warning: null, error: null }]
    ]) {
      await editConnection(page)
      await select.selectOption(value)
      await page.getByRole('dialog').getByRole('button', { name: 'Apply rules', exact: true }).click()
      await saveChanges(page)
      await saveChanges(page)
      const rows = state.submissions.at(-1).rows
      expect(rows.find(row => row.id === 'child')).toMatchObject({ ...flags, parentMustBeNewer: true })
      expect(rows.find(row => row.id === 'child').condition).toBe(value)
      expect(rows.filter(row => row.jobId)).toEqual([initialRows[3]])

      const edge = page.locator('.react-flow__edge')
      await expect(edge).toHaveCount(1)
      const startY = await edge.locator('.react-flow__edge-path').evaluate(path => {
        const start = path.getPointAtLength(0)
        return new DOMPoint(start.x, start.y).matrixTransform(path.getScreenCTM()).y
      })
      const output = await node(page, 'a').locator('[data-handleid="out-output"]').boundingBox()
      expect(startY).toBeCloseTo(output.y + output.height / 2, 0)

    }
    await page.reload()
    await editConnection(page)
    await expect(select).toHaveValue('Unconditional')
    await expect(page.getByRole('dialog').getByRole('checkbox')).toBeChecked()
    expect(state.errors).toEqual([])
  })
}

for (const source of ['SNOWFLAKE', 'POSTGRES']) {
  test(`parent freshness switches dotted and solid connections immediately and persists in ${source}`, async ({ page }) => {
    const state = await setup(page, source, initialRows.map(row => row.id === 'child' ? {
      ...row, parentId: 'a', trigger: 'DEP', success: true, warning: false, error: false, parentMustBeNewer: true
    } : row))
    const edge = page.locator('.react-flow__edge[data-id="child"]')
    const path = edge.locator('.react-flow__edge-path')
    await expect(path).toHaveCSS('stroke-dasharray', '1px, 9px')
    const before = await canvasState(page)
    await editConnection(page)
    await page.getByRole('dialog').getByRole('checkbox').uncheck()
    await page.getByRole('dialog').getByRole('button', { name: 'Apply rules', exact: true }).click()
    await expect(path).toHaveCSS('stroke-dasharray', 'none')
    await expect(path).toHaveCSS('stroke', 'rgb(106, 190, 158)')
    await expect(edge).toHaveAttribute('aria-label', /Parent freshness not required/)
    expect(await canvasState(page)).toEqual(before)
    await saveChanges(page)
    expect(state.submissions[0].rows.find(row => row.id === 'child').parentMustBeNewer).toBe(false)
    await page.reload()
    await expect(path).toHaveCSS('stroke-dasharray', 'none')
    await editConnection(page)
    await page.getByRole('dialog').getByRole('checkbox').check()
    await page.getByRole('dialog').getByRole('button', { name: 'Apply rules', exact: true }).click()
    await expect(path).toHaveCSS('stroke-dasharray', '1px, 9px')
    await page.getByRole('button', { name: 'Undo', exact: true }).click()
    await expect(path).toHaveCSS('stroke-dasharray', 'none')
    expect(state.errors).toEqual([])
  })
}

test('adding a parent before the original parent keeps identities unique and removing it preserves the original connection', async ({ page }) => {
  const state = await setup(page, 'POSTGRES', initialRows.map(row => row.id === 'child' ? {
    ...row, parentId: 'b', trigger: 'DEP', success: true, warning: false, error: false
  } : row))
  await connect(page, 'child', 'a')
  await page.getByRole('dialog').getByRole('button', { name: 'Add connection', exact: true }).click()
  await expect.poll(() => state.submissions.length).toBe(1)
  await saveChanges(page)
  const submitted = state.submissions[0].rows
  expect(new Set(submitted.map(row => row.id)).size).toBe(submitted.length)
  await expect(page.getByRole('alert')).toHaveCount(0)
  await editConnection(page)
  await page.getByRole('dialog').getByRole('button', { name: 'Remove connection', exact: true }).click()
  await expect.poll(() => state.submissions.length).toBe(2)
  await saveChanges(page)
  expect(state.submissions[1].rows.filter(row => row.workflowId === 'child' && !row.jobId).map(row => row.parentId)).toEqual(['b'])
  expect(state.submissions[1].rows.filter(row => row.jobId)).toEqual(state.submissions[0].rows.filter(row => row.jobId))
  await page.reload()
  await expect(page.locator('.react-flow__edge')).toHaveCount(1)
  await expect(page.locator('.react-flow__edge')).toHaveAttribute('aria-label', /Parent B → Child/)
  await expect(page.getByRole('alert')).toHaveCount(0)
  expect(state.errors).toEqual([])
})

test('editing freshness preserves an existing custom outcome combination until a named condition is selected', async ({ page }) => {
  const flags = { success: true, warning: false, error: true }
  const state = await setup(page, 'SNOWFLAKE', initialRows.map(row => row.id === 'child' ? {
    ...row, ...flags, parentId: 'a', trigger: 'DEP', parentMustBeNewer: true
  } : row))
  const edge = page.locator('.react-flow__edge')
  await edge.focus()
  await page.keyboard.press('Enter')
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByRole('combobox', { name: 'Child condition' })).toHaveValue('custom')
  await dialog.getByRole('checkbox').uncheck()
  await dialog.getByRole('button', { name: 'Apply rules', exact: true }).click()
  await saveChanges(page)
  expect(state.submissions[0].rows.find(row => row.id === 'child')).toMatchObject({ ...flags, parentMustBeNewer: false })

  await editConnection(page)
  await page.getByRole('dialog').getByRole('combobox', { name: 'Child condition', exact: true }).selectOption('OnErrorOrWarning')
  await page.getByRole('dialog').getByRole('button', { name: 'Apply rules', exact: true }).click()
  await saveChanges(page)
  expect(state.submissions[1].rows.find(row => row.id === 'child')).toMatchObject({ success: false, warning: true, error: true, parentMustBeNewer: false })
  expect(state.errors).toEqual([])
})

test('keyboard connection and cancelled or rejected lines preserve the draft and viewport', async ({ page }) => {
  const state = await setup(page)
  const before = await canvasState(page)
  await connect(page, 'a', 'a')
  await expect(page.locator('.dependency-canvas-feedback')).toContainText('own parent')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  const output = node(page, 'a').getByRole('button', { name: 'Dependency output for Parent A', exact: true })
  const from = await output.boundingBox()
  const canvas = await page.locator('.dependency-canvas').boundingBox()
  await page.mouse.move(from.x + from.width / 2, from.y + from.height / 2)
  await page.mouse.down()
  await page.mouse.move(canvas.x + 50, canvas.y + 50, { steps: 12 })
  await expect(page.locator('.react-flow__connection-path')).toHaveCSS('stroke', 'rgb(166, 189, 216)')
  await page.mouse.up()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.locator('.react-flow__edge')).toHaveCount(0)
  await output.focus()
  await page.keyboard.press('Enter')
  await node(page, 'child').getByRole('button', { name: 'Dependency input for Child', exact: true }).focus()
  await page.keyboard.press('Enter')
  const dialog = page.getByRole('dialog', { name: 'Add connection · Child', exact: true })
  await expect(dialog.getByLabel('Parent workflow', { exact: true })).toHaveCount(0)
  await expect(dialog.getByLabel('Trigger', { exact: true })).toHaveCount(0)
  await expect(dialog.getByLabel('Allow', { exact: true })).toHaveCount(0)
  await dialog.getByRole('button', { name: 'Cancel', exact: true }).click()
  expect(await canvasState(page)).toEqual(before)
  await saveChanges(page)
  expect(state.errors).toEqual([])
})

async function actionFixture(page, overrides = {}) {
  const workflow = { WORKFLOW_ID: 'child', WORKFLOW_NAME: 'Child', IS_ENABLED: true, source: 'POSTGRES', graphId: 'graph',
    canRun: true, canRunWithChildren: true, run: { status: 'FAILED' }, lastResult: { status: 'FAILED' },
    planning: { status: 'NO PLAN' }, jobs: [], requests: [], ...overrides }
  return setup(page, 'POSTGRES', initialRows, null, { monitorRows: [workflow], runsEnabled: true, revision: 1,
    workflows: [{ WORKFLOW_ID: 'child', IS_ENABLED: workflow.IS_ENABLED }] })
}
async function workflowMenu(page, id = 'child') {
  await node(page, id).locator('.dependency-workflow-tile').click({ button: 'right' })
  return page.getByRole('group', { name: `Actions for ${id === 'child' ? 'Child' : 'Parent A'}`, exact: true })
}

test('right-click runs either saved scope directly without a plan dialog or moving the canvas', async ({ page }) => {
  const state = await actionFixture(page)
  await workflowMenu(page)
  await page.keyboard.press('Escape')
  const before = await canvasState(page)
  for (const [label, includeChildren] of [['Run only this workflow', false], ['Run with downstream dependencies', true]]) {
    const menu = await workflowMenu(page)
    await expect(menu.getByRole('button', { name: label, exact: true })).toBeEnabled()
    await menu.getByRole('button', { name: label, exact: true }).click()
    await expect(page.locator('.od-message')).toContainText('Child queued')
    await expect(page.getByRole('dialog')).toHaveCount(0)
    expect(state.actions.at(-1)).toMatchObject({ method: 'POST', path: '/api/orchestration/task-engine/graphs/graph/runs',
      payload: { workflowId: 'child', includeChildren } })
    expect(state.actions.at(-1).payload.requestId).toBeTruthy()
    expect(await canvasState(page)).toEqual(before)
    await expect.poll(() => state.monitorRequests).toBeGreaterThan(includeChildren ? 2 : 1)
  }
  expect(state.actions).toHaveLength(2)
  expect(state.actions[0].payload.requestId).not.toBe(state.actions[1].payload.requestId)
  expect(state.submissions).toEqual([])
  expect(state.errors).toEqual([])
})

for (const status of ['SUCCESS', 'FAILED']) {
  test(`right-click refreshes a finished ${status} run even while an older status request is delayed`, async ({ page }) => {
    const state = await actionFixture(page, { canRun: false, runUnavailable: 'Workflow is already running.',
      run: { status: 'RUNNING', requestId: 'old-request' }, planning: { status: 'RUNNING' } })
    const previous = state.monitorRequests
    let release
    state.monitorGate = new Promise(resolve => { release = resolve })
    await expect.poll(() => state.monitorRequests).toBeGreaterThan(previous)
    state.monitorRows = state.monitorRows.map(row => ({ ...row, canRun: true, runUnavailable: '',
      run: { status, requestId: 'old-request' }, planning: { status: 'NO PLAN' } }))
    const menu = await workflowMenu(page)
    try {
      await expect(menu.getByRole('button', { name: 'Run only this workflow', exact: true })).toBeEnabled()
      await expect(menu.getByRole('button', { name: 'Run with downstream dependencies', exact: true })).toBeEnabled()
    } finally { release() }
    // A late pre-completion response must not restore the old start restriction.
    await expect(menu.getByRole('button', { name: 'Run only this workflow', exact: true })).toBeEnabled()
    await menu.getByRole('button', { name: 'Run only this workflow', exact: true }).click()
    await expect.poll(() => state.actions.length).toBe(1)
    expect(state.actions[0].payload.requestId).not.toBe('old-request')
    expect(state.errors).toEqual([])
  })
}

test('refreshing the context menu preserves a current parent execution restriction', async ({ page }) => {
  const state = await actionFixture(page, { canRun: false, runUnavailable: 'Waiting for parent Parent A (running) to complete',
    run: { status: 'SUCCESS' } })
  const requests = state.monitorRequests
  const menu = await workflowMenu(page)
  await expect.poll(() => state.monitorRequests).toBeGreaterThan(requests)
  for (const name of ['Run only this workflow', 'Run with downstream dependencies']) {
    await expect(menu.getByRole('button', { name, exact: true })).toBeDisabled()
    await expect(menu.getByRole('button', { name, exact: true })).toHaveAttribute('title', /Waiting for parent/)
  }
  expect(state.actions).toEqual([])
})

test('right-click recovers failed jobs with the current token without showing the recovery plan', async ({ page }) => {
  const state = await actionFixture(page, { run: { status: 'FAILED', recoveryPlan: { cascadeId: 'failed-plan', nodeId: 'failed-node' } } })
  const menu = await workflowMenu(page)
  // Selection opens the inspector and may pan the workflow into view. Recovery
  // itself must preserve that selected viewport and all workflow positions.
  await expect(page.getByRole('region', { name: 'Details for Child', exact: true })).toBeVisible()
  await expect.poll(async () => {
    const card = await node(page, 'child').boundingBox(), area = await page.locator('.dependency-canvas').boundingBox()
    return card.y + card.height <= area.y + area.height
  }).toBe(true)
  const before = await canvasState(page)
  await menu.getByRole('button', { name: 'Recover this workflow', exact: true }).click()
  await expect(page.locator('.od-message')).toContainText('Child recovery queued')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  expect(state.actions).toEqual([
    { method: 'GET', path: '/api/orchestration/task-engine/cascades/failed-plan/nodes/failed-node/recovery-plan', payload: null },
    { method: 'POST', path: '/api/orchestration/task-engine/cascades/failed-plan/nodes/failed-node/recover-jobs', payload: { previewToken: 'recovery-token' } }
  ])
  expect(await canvasState(page)).toEqual(before)
  expect(state.errors).toEqual([])
})

test('right-click resumes native recovery while new runs are blocked', async ({ page }) => {
  const state = await actionFixture(page, { canRun: false, runUnavailable: 'Task recovery paused',
    run: { status: 'UNKNOWN', recovery: { runId: 'paused-run', canRecover: true } } })
  const menu = await workflowMenu(page)
  await expect(menu.getByRole('button', { name: 'Run only this workflow', exact: true })).toBeDisabled()
  await menu.getByRole('button', { name: 'Recover this workflow', exact: true }).click()
  await expect(page.locator('.od-message')).toContainText('recovery queued')
  expect(state.actions).toEqual([{ method: 'POST', path: '/api/orchestration/task-engine/runs/paused-run/recover', payload: null }])
  await expect(page.getByRole('dialog')).toHaveCount(0)
})

test('disable and enable apply immediately while retaining autosaved Notes and positions', async ({ page }) => {
  const state = await actionFixture(page)
  await addNote(page, 'Keep my layout draft')
  await moveWorkflow(page, 'child', 25, 30)
  await workflowMenu(page)
  await page.keyboard.press('Escape')
  const before = await canvasState(page)
  for (const [label, enabled, revision] of [['Disable workflow', false, 1], ['Enable workflow', true, 2]]) {
    const menu = await workflowMenu(page)
    await menu.getByRole('button', { name: label, exact: true }).click()
    await expect(page.locator('.od-message')).toContainText(`Child ${enabled ? 'enabled' : 'disabled'}`)
    expect(state.actions.at(-1)).toEqual({ method: 'PATCH', path: '/api/orchestration/task-engine/configuration/workflows/child', payload: { revision, enabled } })
    await expect(node(page, 'child').locator('.dependency-workflow.is-disabled')).toHaveCount(enabled ? 0 : 1)
    await expect(page.getByRole('button', { name: 'Undo', exact: true })).toBeEnabled()
    await expect(page.locator('.dependency-note-text')).toHaveText('Keep my layout draft')
    expect(await canvasState(page)).toEqual(before)
    await expect.poll(() => state.monitorRequests).toBeGreaterThan(revision)
  }
  expect(state.submissions).toEqual([])
  await saveChanges(page)
  expect(state.layoutSubmissions.at(-1).layout.notes[0].text).toBe('Keep my layout draft')
  expect(state.errors).toEqual([])
})

test('pending connection autosaves block execution and state changes', async ({ page }) => {
  const state = await actionFixture(page, { run: { status: 'FAILED', recoveryPlan: { cascadeId: 'failed-plan', nodeId: 'failed-node' } } })
  state.rejectSave = true
  await connect(page, 'child', 'a')
  await page.getByRole('dialog').getByRole('button', { name: 'Add connection', exact: true }).click()
  const menu = await workflowMenu(page)
  for (const label of ['Run only this workflow', 'Run with downstream dependencies', 'Recover this workflow', 'Disable workflow']) {
    await expect(menu.getByRole('button', { name: label, exact: true })).toBeDisabled()
    await expect(menu.getByRole('button', { name: label, exact: true })).toHaveAttribute('title', /still saving/)
  }
  await page.keyboard.press('Escape')
  await page.getByRole('button', { name: 'Undo', exact: true }).click()
  await expect((await workflowMenu(page)).getByRole('button', { name: 'Run only this workflow', exact: true })).toBeEnabled()
  expect(state.actions).toEqual([])
  expect(state.submissions).toEqual([])
})

test('direct action conflicts retain the graph and recovery errors never start a fresh run', async ({ page }) => {
  const state = await actionFixture(page, { run: { status: 'FAILED', recoveryPlan: { cascadeId: 'failed-plan', nodeId: 'failed-node' } } })
  await workflowMenu(page)
  await page.keyboard.press('Escape')
  const before = await canvasState(page)
  state.actionError = 'Workflow is already running.'
  await (await workflowMenu(page)).getByRole('button', { name: 'Run only this workflow', exact: true }).click()
  await expect(page.getByRole('alert')).toContainText('Workflow is already running.')
  state.actionError = ''; state.recoveryError = 'The recovery plan or configuration changed.'
  await (await workflowMenu(page)).getByRole('button', { name: 'Recover this workflow', exact: true }).click()
  await expect(page.getByRole('alert').filter({ hasText: 'The recovery plan or configuration changed.' })).toBeVisible()
  await expect(page.getByRole('alert').filter({ hasText: 'Workflow is already running.' })).toBeVisible()
  expect(state.actions.filter(action => action.path.endsWith('/runs'))).toHaveLength(1)
  expect(state.actions.filter(action => action.path.endsWith('/recover-jobs'))).toHaveLength(1)
  expect(await canvasState(page)).toEqual(before)
  expect(state.errors).toEqual([])
})

test('unavailable status and nonrecoverable workflows explain disabled direct actions', async ({ page }) => {
  const state = await actionFixture(page)
  await expect((await workflowMenu(page)).getByRole('button', { name: 'Recover this workflow', exact: true })).toHaveAttribute('title', /No recoverable execution/)
  await page.keyboard.press('Escape')
  await page.clock.install({ time: new Date('2026-12-18T12:00:00Z') })
  await page.clock.pauseAt(new Date('2026-12-18T12:00:01Z'))
  state.rejectMonitor = true
  for (let attempt = 0; attempt < 6; attempt++) {
    const requests = state.monitorRequests
    await page.clock.runFor(attempt ? 3000 : 2000)
    await expect.poll(() => state.monitorRequests).toBe(requests + 1)
    if (attempt < 5) await expect(page.getByRole('alert')).toHaveCount(0)
  }
  await expect(page.getByRole('alert')).toContainText('Live run status could not be refreshed')
  const menu = await workflowMenu(page)
  for (const label of ['Run only this workflow', 'Run with downstream dependencies', 'Recover this workflow', 'Disable workflow']) {
    await expect(menu.getByRole('button', { name: label, exact: true })).toBeDisabled()
  }
  expect(state.actions).toEqual([])
})

test('an immediate double activation submits only one execution request', async ({ page }) => {
  const state = await actionFixture(page)
  let release
  state.actionGate = new Promise(resolve => { release = resolve })
  await (await workflowMenu(page)).getByRole('button', { name: 'Run only this workflow', exact: true }).evaluate(button => { button.click(); button.click() })
  await expect.poll(() => state.actions.length).toBe(1)
  release()
  await expect(page.locator('.od-message')).toContainText('Child queued')
  expect(state.actions).toHaveLength(1)
})

test('retrying a direct run reuses its request ID until the server acknowledges it', async ({ page }) => {
  const state = await actionFixture(page)
  state.actionError = 'Response lost; refresh before retrying.'
  await (await workflowMenu(page)).getByRole('button', { name: 'Run only this workflow', exact: true }).click()
  await expect(page.getByRole('alert')).toContainText('Response lost')
  const requestId = state.actions[0].payload.requestId
  state.actionError = ''
  await (await workflowMenu(page)).getByRole('button', { name: 'Run only this workflow', exact: true }).click()
  await expect(page.locator('.od-message')).toContainText('Child queued')
  expect(state.actions[1].payload.requestId).toBe(requestId)
  await expect.poll(() => state.monitorRequests).toBeGreaterThan(2)
  await (await workflowMenu(page)).getByRole('button', { name: 'Run only this workflow', exact: true }).click()
  await expect.poll(() => state.actions.length).toBe(3)
  expect(state.actions[2].payload.requestId).not.toBe(requestId)
})

for (const source of ['POSTGRES', 'SNOWFLAKE']) {
  test(`Note editing retains focus, cursor and color through live refreshes in ${source}`, async ({ page }) => {
    const execution = status => ({ WORKFLOW_ID: 'child', source, run: { status }, lastResult: { status }, jobs: [], requests: [],
      planning: { status: status === 'RUNNING' ? 'RUNNING' : 'NO PLAN' } })
    const state = await setup(page, source, initialRows, null, { monitorRows: [execution('SUCCESS')] })
    async function refresh(status, badge) {
      state.monitorRows = [execution(status)]
      if (source === 'SNOWFLAKE') await page.evaluate(rows => window.dispatchEvent(new CustomEvent('kumo:realtime', {
        detail: { type: 'orchestration_update', data: { ok: true, rows, submissions: [] } }
      })), state.monitorRows)
      await expect(node(page, 'child').getByRole('img', { name: badge, exact: true })).toBeVisible()
    }
    await (await canvasMenu(page)).getByRole('button', { name: 'Add Note', exact: true }).click()
    const create = page.getByRole('dialog', { name: 'Add Note', exact: true })
    const text = create.getByRole('textbox', { name: 'Note text', exact: true })
    await expect(text).toBeFocused()
    await page.keyboard.type('Sales workflows')
    await refresh('RUNNING', 'Running')
    await expect(text).toBeFocused()
    await page.keyboard.press('Enter')
    await page.keyboard.type('Daily loads')
    const red = create.getByRole('radio', { name: 'Red', exact: true })
    await red.check()
    await refresh('SUCCESS', 'Successful run')
    await expect(red).toBeFocused()
    await expect(red).toBeChecked()
    await text.focus()
    await text.evaluate(input => input.setSelectionRange(0, 5))
    await refresh('FAILED', 'Failed run')
    await expect(text).toBeFocused()
    expect(await text.evaluate(input => [input.selectionStart, input.selectionEnd])).toEqual([0, 5])
    await page.keyboard.type('Daily')
    await expect(text).toHaveValue('Daily workflows\nDaily loads')
    await create.getByRole('button', { name: 'Add Note', exact: true }).click()
    const note = page.locator('.react-flow__node-note')
    await expect(note.locator('.dependency-note-text')).toHaveText('Daily workflows\nDaily loads')
    await expect(note.locator('.dependency-note')).toHaveCSS('border-radius', '16px')
    await expect(node(page, 'child').locator('.dependency-workflow-tile')).toHaveCSS('border-radius', '14.4px')
    const before = await canvasState(page)
    await note.getByRole('button', { name: 'Edit Note', exact: true }).click()
    const edit = page.getByRole('dialog', { name: 'Edit Note', exact: true })
    await expect(edit.getByRole('textbox', { name: 'Note text', exact: true })).toBeFocused()
    await edit.getByRole('textbox', { name: 'Note text', exact: true }).evaluate(input => input.setSelectionRange(input.value.length, input.value.length))
    await page.keyboard.type(' in progress')
    await refresh('RUNNING', 'Running')
    await expect(edit.getByRole('textbox', { name: 'Note text', exact: true })).toBeFocused()
    await page.keyboard.type('!')
    await expect(edit.getByRole('textbox', { name: 'Note text', exact: true })).toHaveValue('Daily workflows\nDaily loads in progress!')
    await page.keyboard.press('Escape')
    await expect(edit).toHaveCount(0)
    await expect(note.locator('.dependency-note-text')).toHaveText('Daily workflows\nDaily loads')
    expect(await canvasState(page)).toEqual(before)
    expect(state.submissions).toEqual([])
    expect(state.errors).toEqual([])
  })
}

async function createView(page, name) {
  await page.getByRole('button', { name: '+ New worksheet', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'New worksheet', exact: true })
  await dialog.getByRole('textbox', { name: 'Worksheet name' }).fill(name)
  await dialog.getByRole('button', { name: 'Create worksheet', exact: true }).click()
  await expect(page.getByRole('tab', { name, exact: true })).toHaveAttribute('aria-selected', 'true')
}
async function addToView(page, names) {
  await page.getByRole('button', { name: 'Add workflow to this worksheet', exact: true }).click()
  const dialog = page.getByRole('dialog', { name: 'Add workflow to this worksheet', exact: true })
  for (const name of names) await dialog.getByRole('checkbox', { name, exact: true }).check()
  await dialog.getByRole('button', { name: /^Add selected/ }).click()
}
const linkedViewRows = initialRows.map(row => row.id === 'child' ? { ...row, parentId: 'a', trigger: 'DEP', success: true, warning: false, error: false } : row)

for (const source of ['POSTGRES', 'SNOWFLAKE']) {
  test(`named worksheets share membership and independent Notes across users in ${source}`, async ({ page, context }) => {
    const shared = { layouts: {} }
    const state = await setup(page, source, linkedViewRows, shared)
    await createView(page, 'Daily load')
    await expect(page.locator('.react-flow__node-workflow')).toHaveCount(0)
    await addToView(page, ['Parent A', 'Child'])
    await expect(node(page, 'a')).toBeVisible()
    await expect(node(page, 'child')).toBeVisible()
    await expect(node(page, 'b')).toHaveCount(0)
    await expect(page.locator('.react-flow__edge')).toHaveCount(1)
    await addNote(page, 'Daily group')
    const daily = await canvasState(page)
    await page.getByRole('tab', { name: 'All workflows', exact: true }).click()
    await expect(page.locator('.react-flow__node-workflow')).toHaveCount(3)
    await expect(page.locator('.react-flow__node-note')).toHaveCount(0)
    await page.getByRole('tab', { name: 'Daily load', exact: true }).click()
    await expect(page.locator('.react-flow__node-note')).toHaveCount(1)
    await expect.poll(() => canvasState(page)).toEqual(daily)
    await saveChanges(page)
    expect(state.submissions).toEqual([])
    expect(state.layoutSubmissions.at(-1).layout.views[0]).toMatchObject({ name: 'Daily load', workflowIds: ['a', 'child'] })
    expect(Object.keys(state.layoutSubmissions.at(-1).layout.views[0].positions).sort()).toEqual(['a', 'child'])
    const second = await context.newPage()
    const other = await setup(second, source, linkedViewRows, shared, { actor: 'Bob' })
    await second.getByRole('tab', { name: 'Daily load', exact: true }).click()
    await expect(node(second, 'b')).toHaveCount(0)
    await expect(second.locator('.dependency-note-text')).toHaveText('Daily group')
    await page.getByRole('button', { name: 'Rename worksheet', exact: true }).click()
    await page.getByRole('textbox', { name: 'Worksheet name' }).fill('Conflicting name')
    await second.getByRole('button', { name: 'Rename worksheet', exact: true }).click()
    await second.getByRole('textbox', { name: 'Worksheet name' }).fill('Daily renamed')
    await second.getByRole('dialog').getByRole('button', { name: 'Rename worksheet', exact: true }).click()
    await saveChanges(second)
    await page.getByRole('dialog').getByRole('button', { name: 'Rename worksheet', exact: true }).click()
    await expect(page.getByRole('alert')).toContainText('Last shared edit by Bob')
    await page.getByRole('button', { name: 'Dismiss error', exact: true }).click()
    await expect(page.getByRole('alert')).toHaveCount(0)
    await page.getByRole('button', { name: 'Resolve conflict', exact: true }).click()
    await expect(page.getByRole('alert')).toContainText('Bob')
    await expect(page.getByRole('tab', { name: 'Conflicting name', exact: true })).toBeVisible()
    await page.getByRole('button', { name: 'Use shared changes', exact: true }).click()
    await expect(page.getByRole('tab', { name: 'Daily renamed', exact: true })).toBeVisible()
    expect(other.submissions).toEqual([])
    expect(state.errors).toEqual([])
    expect(other.errors).toEqual([])
    await second.close()
  })

  test(`removing workflows and deleting a worksheet retain the executable graph in ${source}`, async ({ page }) => {
    const state = await setup(page, source, linkedViewRows)
    await createView(page, 'Small view')
    await addToView(page, ['Parent A', 'Child'])
    await saveChanges(page)
    await node(page, 'child').locator('.workflow-flow-group-icon').click({ button: 'right' })
    await page.getByRole('button', { name: 'Remove workflow from this worksheet', exact: true }).click()
    await expect(node(page, 'child')).toHaveClass(/react-flow__node-reference/)
    await expect(page.locator('.react-flow__edge')).toHaveCount(1)
    await page.getByRole('tab', { name: 'All workflows', exact: true }).click()
    await expect(node(page, 'child')).toBeVisible()
    await expect(page.locator('.react-flow__edge')).toHaveCount(1)
    await page.getByRole('button', { name: 'Undo', exact: true }).click()
    await page.getByRole('tab', { name: 'Small view', exact: true }).click()
    await expect(node(page, 'child')).toBeVisible()
    await createView(page, 'Another view')
    await page.getByRole('button', { name: 'Rename worksheet', exact: true }).click()
    await page.getByRole('textbox', { name: 'Worksheet name' }).fill('small VIEW')
    await expect(page.getByRole('dialog').getByRole('button', { name: 'Rename worksheet', exact: true })).toBeDisabled()
    await page.keyboard.press('Escape')
    await page.getByRole('button', { name: 'Delete worksheet Another view', exact: true }).click()
    await page.getByRole('dialog').getByRole('button', { name: 'Delete worksheet', exact: true }).click()
    await page.getByRole('button', { name: 'Delete worksheet Small view', exact: true }).click()
    await page.getByRole('dialog').getByRole('button', { name: 'Delete worksheet', exact: true }).click()
    await expect(page.getByRole('tab', { name: 'Small view', exact: true })).toHaveCount(0)
    await expect(node(page, 'child')).toBeVisible()
    await saveChanges(page)
    expect(state.layoutSubmissions.at(-1).layout.views).toEqual([])
    expect(state.submissions).toEqual([])
    await page.reload()
    await expect(page.getByRole('tab', { name: 'All workflows', exact: true })).toBeVisible()
    await expect(page.locator('.react-flow__edge')).toHaveCount(1)
    expect(state.errors).toEqual([])
  })
}

test('workflow and job details stay in the bottom panel during live refresh without moving the canvas', async ({ page }) => {
  const workflows = [{ WORKFLOW_ID: 'child', WORKFLOW_NAME: 'Child', WORKFLOW_GROUP: 'Daily', DESCRIPTION: 'Daily pipeline', JOB_EXECUTION_MODE: 'SEQUENTIAL', IS_ENABLED: true }]
  const jobs = [{ JOB_ID: 'job', JOB_NAME: 'Assigned SQL job', JOB_TYPE: 'SQL', JOB_LAYER: 'RAW', IS_ENABLED: false, DESCRIPTION: 'Read source', SQL_COMMAND: 'SELECT 1 AS result;' }]
  const state = await setup(page, 'POSTGRES', initialRows, null, { workflows, jobs,
    monitorRows: [{ WORKFLOW_ID: 'child', source: 'POSTGRES', IS_ENABLED: true, run: { status: 'RUNNING' }, planning: { status: 'RUNNING' }, jobs: [{ JOB_ID: 'job', run: { status: 'RUNNING' } }] }] })
  const before = await canvasState(page)
  await node(page, 'child').locator('.workflow-flow-group-icon').click()
  const inspector = page.getByRole('region', { name: 'Details for Child', exact: true })
  await expect(inspector).toBeVisible()
  await expect.poll(async () => {
    const card = await node(page, 'child').boundingBox(), area = await page.locator('.dependency-canvas').boundingBox()
    return card.y + card.height <= area.y + area.height
  }).toBe(true)
  const opened = await canvasState(page)
  expect(opened.positions).toEqual(before.positions)
  expect(opened.viewport.match(/scale\([^)]+\)/)[0]).toEqual(before.viewport.match(/scale\([^)]+\)/)[0])
  await expect(inspector.getByRole('tab', { name: 'Tasks', exact: true })).toHaveAttribute('aria-selected', 'true')
  await inspector.getByRole('button', { name: 'Assigned SQL job', exact: true }).click()
  const details = inspector.getByRole('complementary', { name: 'Job details for Assigned SQL job', exact: true })
  await expect(details).toContainText('SELECT 1 AS result;')
  await expect(inspector.getByRole('row', { name: /Assigned SQL job/ })).toContainText('No')
  const calls = state.monitorRequests
  state.monitorRows[0] = { ...state.monitorRows[0], run: { status: 'IDLE' }, planning: { status: 'NO PLAN' }, lastResult: { status: 'SUCCESS' }, jobs: [{ JOB_ID: 'job', run: { status: 'IDLE' }, lastResult: { status: 'SUCCESS' } }] }
  await expect.poll(() => state.monitorRequests).toBeGreaterThan(calls)
  await expect(inspector.getByRole('row', { name: /Assigned SQL job/ })).toContainText('SUCCESS')
  await expect(details).toBeVisible()
  await inspector.getByRole('tab', { name: 'Properties', exact: true }).click()
  await expect(inspector).toContainText('Daily pipeline')
  expect(await canvasState(page)).toEqual(opened)
  await inspector.getByRole('tab', { name: 'Tasks', exact: true }).click()
  await page.screenshot({ path: test.info().outputPath('dependency-workspace-inspector.png'), fullPage: true })
  await inspector.getByRole('button', { name: 'Close details', exact: true }).click()
  await expect(inspector).toHaveCount(0)
  await page.locator('.dependency-canvas .react-flow__controls-fitview').click()
  await node(page, 'a').locator('.workflow-flow-group-icon').click({ button: 'right' })
  await expect(page.getByRole('region', { name: 'Details for Parent A', exact: true })).toBeVisible()
  expect(state.actions).toEqual([])
  expect(state.errors).toEqual([])
})

test('worksheet tabs retain draft positions, Notes and zoom, constrain connected search and support keyboard navigation', async ({ page }) => {
  const state = await setup(page, 'POSTGRES', linkedViewRows)
  await node(page, 'a').focus()
  await page.keyboard.press('Enter')
  await page.keyboard.press('ArrowRight')
  const allPosition = await position(node(page, 'a'))
  await addNote(page, 'All workflows note', 'Green')
  const all = await canvasState(page)
  await createView(page, 'Daily')
  await addToView(page, ['Parent A', 'Child'])
  await node(page, 'a').focus()
  await page.keyboard.press('Enter')
  await page.keyboard.press('ArrowRight')
  const dailyPosition = await position(node(page, 'a'))
  expect(dailyPosition).not.toEqual(allPosition)
  await addNote(page, 'Daily note', 'Yellow')
  const daily = await canvasState(page)
  await page.getByRole('tab', { name: 'All workflows', exact: true }).click()
  await expect(page.locator('.dependency-note-text')).toHaveText('All workflows note')
  expect(await position(node(page, 'a'))).toEqual(allPosition)
  await expect.poll(() => canvasState(page)).toEqual(all)
  await page.getByRole('tab', { name: 'All workflows', exact: true }).focus()
  await page.keyboard.press('ArrowRight')
  await expect(page.getByRole('tab', { name: 'Daily', exact: true })).toBeFocused()
  await expect.poll(() => canvasState(page)).toEqual(daily)
  expect(await position(node(page, 'a'))).toEqual(dailyPosition)
  await showConnected(page, 'a')
  await expect(node(page, 'b')).toHaveCount(0)
  await (await canvasMenu(page)).getByRole('button', { name: 'Show all workflows in this worksheet', exact: true }).click()
  await expect(page.locator('.react-flow__node-workflow')).toHaveCount(2)
  await page.getByRole('combobox', { name: 'Search dependency canvas' }).fill('Parent B')
  await expect(page.getByRole('listbox')).toContainText('No workflows found')
  await page.keyboard.press('Escape')
  await saveChanges(page)
  expect(state.layoutSubmissions.at(-1).layout.notes[0].text).toEqual('All workflows note')
  expect(state.layoutSubmissions.at(-1).layout.views[0].notes[0].text).toEqual('Daily note')
  await page.setViewportSize({ width: 390, height: 844 })
  await page.getByRole('combobox', { name: 'Search dependency canvas' }).fill('Child')
  await page.getByRole('option', { name: 'Child', exact: true }).click()
  await expect(page.getByRole('region', { name: 'Details for Child', exact: true })).toBeVisible()
  await expect(page.getByRole('tab', { name: 'Tasks', exact: true })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  await page.screenshot({ path: test.info().outputPath('dependency-workspace-mobile.png'), fullPage: true })
  expect(state.errors).toEqual([])
})


for (const source of ['POSTGRES', 'SNOWFLAKE']) {
  test(`worksheet external parents and children are direct read-only references in ${source}`, async ({ page }) => {
    const workflow = (id, name, parentId = null) => ({ ...base, id, workflowId: id, name, parentId, trigger: parentId ? 'DEP' : null })
    const rows = [workflow('grandparent', 'Grandparent'), workflow('a', 'Parent A', 'grandparent'),
      workflow('child', 'Child', 'a'), workflow('down', 'Downstream', 'child'), workflow('grandchild', 'Grandchild', 'down'), workflow('b', 'Unrelated')]
    const shared = { layouts: {} }
    const state = await setup(page, source, rows, shared)
    await createView(page, 'Focused worksheet')
    await addToView(page, ['Child'])
    await expect(page.locator('.react-flow__node-workflow')).toHaveCount(1)
    await expect(page.locator('.react-flow__node-reference')).toHaveCount(2)
    await expect(node(page, 'grandparent')).toHaveCount(0)
    await expect(node(page, 'grandchild')).toHaveCount(0)
    await expect(node(page, 'b')).toHaveCount(0)
    await expect(page.locator('.react-flow__edge')).toHaveCount(2)
    for (const id of ['a', 'down']) {
      const reference = node(page, id)
      await expect(reference).toHaveAttribute('aria-disabled', 'true')
      await expect(reference).not.toHaveAttribute('tabindex')
      await expect(reference.locator('.dependency-workflow')).toHaveAttribute('title', /Outside this worksheet/)
      await expect(reference.locator('.dependency-reference-label')).toHaveText('External dependency')
      await expect(reference.getByRole('button')).toHaveCount(0)
      await expect(reference.locator('.dependency-workflow-symbols')).toHaveCSS('filter', 'grayscale(1)')
      const before = await position(reference)
      await moveWorkflow(page, id, 40, 35)
      expect(await position(reference)).toBe(before)
      await reference.locator('.workflow-flow-group-icon').click()
      await reference.locator('.workflow-flow-group-icon').click({ button: 'right' })
      await expect(page.locator('.dependency-inspector')).toHaveCount(0)
      await expect(page.locator('.om-action-options')).toHaveCount(0)
      await expect(reference).not.toHaveClass(/selected/)
    }
    const edge = page.locator('.dependency-reference-edge').first()
    await expect(edge).not.toHaveAttribute('tabindex')
    await expect(edge.locator('.react-flow__edge-path')).toHaveCSS('stroke', 'rgb(154, 156, 165)')
    await edge.dispatchEvent('click')
    await edge.dispatchEvent('keydown', { key: 'Enter' })
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await connect(page, 'down', 'child', true)
    await expect(page.getByRole('dialog')).toHaveCount(0)
    await moveWorkflow(page, 'child', 20, 20)
    await saveChanges(page)
    const saved = state.layoutSubmissions.at(-1).layout.views[0]
    expect(saved.workflowIds).toEqual(['child'])
    expect(Object.keys(saved.positions)).toEqual(['child'])
    await page.screenshot({ path: test.info().outputPath('worksheet-external-dependencies.png'), fullPage: true })
    const parentPosition = await position(node(page, 'a'))
    await addToView(page, ['Parent A'])
    await expect(node(page, 'a')).toHaveClass(/react-flow__node-workflow/)
    expect(await position(node(page, 'a'))).toBe(parentPosition)
    await expect(node(page, 'a').getByRole('button', { name: 'Dependency output for Parent A', exact: true })).toBeVisible()
    const editable = await editConnection(page, 'child')
    await expect(editable).toBeVisible()
    await editable.getByRole('button', { name: 'Cancel', exact: true }).click()
    await node(page, 'a').locator('.workflow-flow-group-icon').click({ button: 'right' })
    await page.getByRole('button', { name: 'Remove workflow from this worksheet', exact: true }).click()
    await expect(node(page, 'a')).toHaveClass(/react-flow__node-reference/)
    await expect(node(page, 'grandparent')).toHaveCount(0)
      await saveChanges(page)
    expect(Object.keys(state.layoutSubmissions.at(-1).layout.views[0].positions)).toEqual(['child'])
    await page.reload()
    await page.getByRole('tab', { name: 'Focused worksheet', exact: true }).click()
    await expect(page.locator('.react-flow__node-reference')).toHaveCount(2)
    await expect(page.locator('.react-flow__edge')).toHaveCount(2)
    await page.getByRole('tab', { name: 'All workflows', exact: true }).click()
    await expect(page.locator('.react-flow__node-reference')).toHaveCount(0)
    await expect(page.locator('.react-flow__node-workflow')).toHaveCount(6)
    expect(state.submissions).toEqual([])
    expect(state.actions).toEqual([])
    expect(state.errors).toEqual([])
  })
}


for (const source of ['POSTGRES', 'SNOWFLAKE']) {
  test(`Delete Note from the popup is scoped to the worksheet and saved for other users in ${source}`, async ({ page, context }) => {
    const shared = { layouts: {} }
    const state = await setup(page, source, initialRows, shared)
    await addNote(page, 'All workflows note')
    await createView(page, 'Notes worksheet')
    await addToView(page, ['Child'])
    await addNote(page, 'Worksheet note')
    await saveChanges(page)
    const note = page.locator('.react-flow__node-note')
    async function deleteFromPopup() {
      await note.locator('.dependency-note-heading').click({ button: 'right', position: { x: 25, y: 12 } })
      await page.getByRole('group', { name: 'Actions for Note', exact: true }).getByRole('button', { name: 'Delete Note', exact: true }).click()
      await expect(note).toHaveCount(0)
      await expect(page.locator('.om-action-options')).toHaveCount(0)
      await expect(page.getByRole('combobox', { name: 'Search dependency canvas' })).toBeFocused()
    }
    await deleteFromPopup()
    await page.getByRole('button', { name: 'Undo', exact: true }).click()
    await expect(note.locator('.dependency-note-text')).toHaveText('Worksheet note')
    await deleteFromPopup()
    await saveChanges(page)
    expect(state.layoutSubmissions.at(-1).layout.views[0].notes).toEqual([])
    expect(state.layoutSubmissions.at(-1).layout.notes[0].text).toBe('All workflows note')
    const second = await context.newPage()
    const other = await setup(second, source, initialRows, shared)
    await expect(second.locator('.dependency-note-text')).toHaveText('All workflows note')
    await second.getByRole('tab', { name: 'Notes worksheet', exact: true }).click()
    await expect(second.locator('.react-flow__node-note')).toHaveCount(0)
    await expect(node(second, 'child')).toBeVisible()
    expect(state.submissions).toEqual([])
    expect(state.errors).toEqual([])
    expect(other.errors).toEqual([])
    await second.close()
  })
}


for (const source of ['POSTGRES', 'SNOWFLAKE']) {
  test(`connector dots can be selected again after background or Escape cancellation in ${source}`, async ({ page }) => {
    const state = await setup(page, source)
    const before = await canvasState(page)
    const success = node(page, 'a').getByRole('button', { name: 'Dependency output for Parent A', exact: true })
    const background = page.locator('.dependency-canvas .react-flow__pane')
    await success.click()
    await expect(success).toHaveClass(/clickconnecting/)
    await background.click({ position: { x: 50, y: 50 } })
    await expect(page.locator('.react-flow__handle.clickconnecting')).toHaveCount(0)
    await success.click()
    await expect(success).toHaveClass(/clickconnecting/)
    await background.click({ position: { x: 50, y: 50 } })
    for (const id of ['a', 'b', 'b']) {
      const output = node(page, id).getByRole('button', { name: `Dependency output for Parent ${id.toUpperCase()}`, exact: true })
      await output.click()
      await expect(output).toHaveClass(/clickconnecting/)
      await page.keyboard.press('Escape')
      await expect(page.locator('.react-flow__handle.clickconnecting')).toHaveCount(0)
    }
    expect(await canvasState(page)).toEqual(before)
    await saveChanges(page)
    await success.focus()
    await page.keyboard.press('Enter')
    await expect(success).toHaveClass(/clickconnecting/)
    const input = node(page, 'child').getByRole('button', { name: 'Dependency input for Child', exact: true })
    await input.focus()
    await page.keyboard.press('Enter')
    const dialog = page.getByRole('dialog', { name: 'Add connection · Child', exact: true })
    await expect(dialog).toBeVisible()
    await expect(dialog.getByLabel('Child condition', { exact: true })).toHaveValue('OnSuccess')
    await dialog.getByRole('button', { name: 'Cancel', exact: true }).click()
    await expect(page.locator('.react-flow__handle.clickconnecting')).toHaveCount(0)
    await success.click()
    await expect(success).toHaveClass(/clickconnecting/)
    await input.click()
    await expect(dialog).toBeVisible()
    await dialog.getByRole('button', { name: 'Cancel', exact: true }).click()
    expect(state.submissions).toEqual([])
    expect(state.errors).toEqual([])
  })
}

const executionPlanId = '11111111-1111-4111-8111-111111111111'
const completedPlanId = '22222222-2222-4222-8222-222222222222'
const otherPlanId = '33333333-3333-4333-8333-333333333333'
async function executionPlansFixture(page, source = 'POSTGRES', rows = initialRows) {
  await page.clock.install({ time: new Date('2026-12-14T10:00:00Z') })
  const state = await setup(page, source, rows)
  const planNode = (key, name, status, parents = []) => ({ key, workflowId: key, name, status, parents, issues: [], mode: 'SEQUENTIAL',
    jobs: [{ key: key + '-sql', name: name + ' saved SQL', type: 'SQL', layer: 'RAW', status }] })
  const rule = { key: 'a', name: 'Parent A snapshot', inPlan: true, allow: true, success: true, warning: false, error: false, parentMustBeNewer: true }
  const current = { id: executionPlanId, name: 'Started from Parent A', status: 'RUNNING', active: true, rootKey: 'a', configurationRevision: 7,
    requestedAt: '2026-12-14T09:00:00Z', requestedBy: 'Operator', trigger: 'MANUAL', workflowCount: 2, omitted: [],
    members: ['a', 'child'], nodes: [planNode('a', 'Parent A snapshot', 'SUCCESS'), planNode('child', 'Child snapshot', 'WAITING', [rule])] }
  const old = { ...current, id: completedPlanId, name: 'Older Child plan', status: 'SUCCESS', active: false, rootKey: 'child', configurationRevision: 6,
    requestedAt: '2026-12-13T09:00:00Z', endedAt: '2026-12-13T09:05:00Z', workflowCount: 1, members: ['child'], nodes: [planNode('child', 'Original Child name', 'SUCCESS')] }
  const other = { ...old, id: otherPlanId, name: 'Parent B only', members: ['b'], rootKey: 'b', nodes: [planNode('b', 'Parent B snapshot', 'SUCCESS')] }
  Object.assign(state, { plans: [current, old, other], planReads: [], planWrites: [], planGates: {}, rejectPlans: false, rejectPlanDetail: false })
  await page.route('**/api/orchestration/task-engine/plans**', async route => {
    const request = route.request(), url = new URL(request.url()), path = url.pathname
    state.planReads.push(path + url.search)
    if (request.method() !== 'GET') state.planWrites.push(path)
    if (path.endsWith('/plans')) {
      if (state.rejectPlans) return route.fulfill({ status: 503, json: { error: 'Plans unavailable' } })
      const workflowId = url.searchParams.get('workflowId'), status = url.searchParams.get('status')
      const search = url.searchParams.get('search')?.toLowerCase()
      let plans = state.plans.filter(plan => (!workflowId || plan.members.includes(workflowId)) && (!status || (status === 'ACTIVE' ? plan.active : plan.status === status))
        && (!search || String(plan.planNumber) === search || plan.name.toLowerCase().includes(search)))
      const before = url.searchParams.get('before'), limit = Number(url.searchParams.get('limit') || 20)
      if (before) plans = plans.slice(plans.findIndex(plan => plan.id === before) + 1)
      return route.fulfill({ json: { ok: true, source, plans: plans.slice(0, limit), nextCursor: plans.length > limit ? plans[limit - 1].id : null } })
    }
    const id = path.split('/')[5]
    if (state.planGates[id]) await state.planGates[id]
    if (state.rejectPlanDetail) return route.fulfill({ status: 503, json: { error: 'Plan detail unavailable' } })
    if (path.endsWith('/decisions')) return route.fulfill({ json: { ok: true, nextCursor: null, decisions: [
      { id: '103', decidedAt: '2026-12-14T09:01:00Z', workflowKey: 'child', workflowName: 'Child snapshot', decision: 'NODE_BLOCKED', component: 'dependency',
        facts: { blockers: [{ parent: 'a', reason: 'Parent result is too old' }], parentChecks: [
          { parent: 'a', state: 'SUCCESS', decision: 'STALE_PARENT', rule, endedAt: '2026-12-14T08:00:00Z', childLastStartedAt: '2026-12-14T08:30:00Z' }
        ] } }
    ] } })
    return route.fulfill({ json: { ok: true, plan: state.plans.find(plan => plan.id === id) } })
  })
  return state
}
async function openDependencyPlans(page, id = 'child') {
  await node(page, id).locator('.dependency-workflow-tile').click()
  const inspector = page.getByRole('region', { name: `Details for ${id === 'child' ? 'Child' : 'Parent B'}`, exact: true })
  await inspector.getByRole('tab', { name: 'Execution plans', exact: true }).click()
  return inspector
}

test('dependency bottom panel shows accepted plans and recorded decisions inline across Worksheet boundaries', async ({ page }) => {
  const state = await executionPlansFixture(page)
  await createView(page, 'Child worksheet')
  await addToView(page, ['Child'])
  const inspector = await openDependencyPlans(page)
  await expect(inspector.locator('.dependency-plan-list')).toBeVisible()
  await expect(inspector.locator('.dm-plan-id')).toHaveText('Plan ' + executionPlanId)
  const width = (await inspector.locator('.dependency-execution-plans').boundingBox()).width
  const listBox = await inspector.locator('.dependency-plan-list').boundingBox()
  const detailBox = await inspector.locator('.dependency-plan-details').boundingBox()
  expect(detailBox.x).toBeGreaterThanOrEqual(listBox.x + listBox.width - 1)
  expect(detailBox.width).toBeLessThan(width)
  await expect(inspector.locator('.dm-plan-header')).toContainText('Configuration revision 7')
  const plan = inspector.getByRole('region', { name: 'Execution plan', exact: true })
  await expect(plan.locator('.run-plan-node > summary').filter({ hasText: 'Parent A snapshot' })).toContainText('SUCCESS')
  await expect(plan.locator('.run-plan-node > summary').filter({ hasText: 'Child snapshot' })).toContainText('WAITING')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(node(page, 'a')).toHaveCount(0)
  await inspector.getByRole('tab', { name: 'Decision history', exact: true }).click()
  const decision = inspector.locator('.dm-decision-table > tbody > tr')
  await expect(decision).toContainText('Parent result is too old')
  await decision.locator('.dm-decision-details > summary').click()
  await expect(decision).toContainText('Too old · fails')
  await expect(decision).toContainText('Parent A snapshot')
  await inspector.getByRole('tab', { name: 'Execution plan', exact: true }).click()
  const child = inspector.locator('.run-plan-node').filter({ has: page.locator(':scope > summary', { hasText: 'Child snapshot' }) })
  await child.locator(':scope > summary').click()
  await child.locator('.run-plan-jobs > summary').click()
  await expect(child).toContainText('Child snapshot saved SQL')
  expect(state.planReads.some(path => path.includes('workflowId=child') && new URL('http://localhost'+path).searchParams.get('limit') === '10')).toBe(true)
  expect(state.planWrites).toEqual([])
  expect(state.actions).toEqual([])
  expect(state.submissions).toEqual([])
  expect(state.errors).toEqual([])
  await page.screenshot({ path: test.info().outputPath('dependency-execution-plans.png'), fullPage: true })
})

test('execution plan selection, expanded nodes and canvas stay stable through live plan refresh', async ({ page }) => {
  const state = await executionPlansFixture(page)
  const inspector = await openDependencyPlans(page)
  const child = inspector.locator('.run-plan-node').filter({ has: page.locator(':scope > summary', { hasText: 'Child snapshot' }) })
  await child.locator(':scope > summary').click()
  await child.locator('.run-plan-jobs > summary').click()
  await expect.poll(async () => {
    const card = await node(page, 'child').boundingBox(), area = await page.locator('.dependency-canvas').boundingBox()
    return card.y + card.height <= area.y + area.height
  }).toBe(true)
  const before = await canvasState(page)
  state.plans[0].nodes[1].status = 'RUNNING'
  await page.clock.runFor(2500)
  await expect(child.locator(':scope > summary')).toContainText('RUNNING')
  await expect(child).toHaveAttribute('open', '')
  await expect(child.locator('.run-plan-jobs')).toHaveAttribute('open', '')
  expect(await canvasState(page)).toEqual(before)
  const listReads = state.planReads.filter(path => path.split('?')[0].endsWith('/plans')).length
  await page.clock.runFor(6000)
  await expect(inspector.locator('.dm-plan-id')).toHaveText('Plan ' + executionPlanId)
  await expect(child).toHaveAttribute('open', '')
  expect(state.planReads.filter(path => path.split('?')[0].endsWith('/plans')).length).toBeGreaterThan(listReads)
  expect(await canvasState(page)).toEqual(before)
  const count = state.planReads.length
  await inspector.getByRole('tab', { name: 'Tasks', exact: true }).click()
  await page.clock.runFor(6000)
  expect(state.planReads.length).toBe(count)
  expect(state.errors).toEqual([])
})

test('execution plan list retries and retains the selected plan through detail errors', async ({ page }) => {
  const state = await executionPlansFixture(page)
  state.rejectPlans = true
  const inspector = await openDependencyPlans(page)
  await expect(inspector.getByRole('alert')).toContainText('Plans unavailable')
  await expect(inspector.locator('.dependency-plan-list')).toBeVisible()
  state.rejectPlans = false
  await inspector.getByRole('button', { name: 'Retry loading plans', exact: true }).click()
  await expect(inspector.locator('.dm-plan-header')).toContainText('Started from Parent A')
  state.rejectPlanDetail = true
  await page.clock.runFor(2500)
  await expect(inspector.getByRole('alert').filter({ hasText: 'Plan detail unavailable' })).toBeVisible()
  await expect(inspector.locator('.run-plan')).toContainText('Child snapshot')
  await expect(inspector.locator('.dm-plan-id')).toHaveText('Plan ' + executionPlanId)
  state.rejectPlanDetail = false
  await page.clock.runFor(2500)
  await expect(inspector.getByRole('alert')).toHaveCount(2)
  while (await inspector.getByRole('alert').count()) await inspector.getByRole('alert').first().getByRole('button', { name: 'Dismiss error' }).click()
  await expect(inspector.getByRole('alert')).toHaveCount(0)
  expect(state.planWrites).toEqual([])
  expect(state.errors).toEqual([])
})

test('switching workflows ignores a late plan response and plan controls fit on mobile', async ({ page }) => {
  const state = await executionPlansFixture(page)
  let release
  state.planGates[executionPlanId] = new Promise(resolve => { release = resolve })
  const inspector = await openDependencyPlans(page)
  await expect(inspector).toContainText('Loading execution plan…')
  await inspector.getByRole('button', { name: 'Close details', exact: true }).click()
  await page.locator('.dependency-canvas .react-flow__controls-fitview').click()
  const next = await openDependencyPlans(page, 'b')
  await expect(next.locator('.dm-plan-header')).toContainText('Parent B only')
  release()
  await expect(next.locator('.run-plan')).toContainText('Parent B snapshot')
  await expect(next.locator('.run-plan')).not.toContainText('Child snapshot')
  await page.setViewportSize({ width: 390, height: 844 })
  await expect(next.locator('.dependency-plan-list')).toBeVisible()
  await next.locator('.dm-plan-id').scrollIntoViewIfNeeded()
  await expect(next.locator('.dm-plan-id')).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  await page.screenshot({ path: test.info().outputPath('dependency-execution-plans-mobile.png'), fullPage: true })
  expect(state.errors).toEqual([])
})

test('empty and unavailable saved plans do not affect workflow editing', async ({ page }) => {
  const state = await executionPlansFixture(page)
  state.plans = []
  const inspector = await openDependencyPlans(page)
  await expect(inspector).toContainText('No saved execution plans for this workflow.')
  await inspector.getByRole('tab', { name: 'Properties', exact: true }).focus()
  await page.keyboard.press('ArrowRight')
  await expect(inspector.getByRole('tab', { name: 'Execution plans', exact: true })).toBeFocused()
  await page.keyboard.press('Home')
  await expect(inspector.getByRole('tab', { name: 'Tasks', exact: true })).toBeFocused()
  expect(state.actions).toEqual([])
  expect(state.submissions).toEqual([])
})

test('Snowflake source explains saved execution plan availability without PostgreSQL plan requests', async ({ page }) => {
  const state = await executionPlansFixture(page, 'SNOWFLAKE')
  const inspector = await openDependencyPlans(page)
  await expect(inspector).toContainText('Saved execution plans are available for the PostgreSQL engine.')
  expect(state.planReads).toEqual([])
  expect(state.errors).toEqual([])
})

async function activeTaskPlansFixture(page) {
  const state = await executionPlansFixture(page)
  const request = (cascadeId, status, planStatus = 'RUNNING', jobId = 'job') => ({ cascadeId, status, planStatus,
    runId: 'run-' + cascadeId, requestId: 'request-' + cascadeId,
    jobs: [{ jobId, status, runId: 'job-run-' + cascadeId }] })
  const requests = [request(executionPlanId, 'RUNNING'), request(completedPlanId, 'PENDING', 'QUEUED'),
    request('finished-plan', 'SUCCESS', 'SUCCESS'), request('other-job-plan', 'RUNNING', 'RUNNING', 'other-job')]
  state.monitorRows = [{ WORKFLOW_ID: 'child', source: 'POSTGRES', requests, planning: { status: 'WAITING' },
    run: { status: 'FAILED' }, lastResult: { status: 'FAILED' },
    jobs: [{ JOB_ID: 'job', run: { status: 'FAILED' }, lastResult: { status: 'FAILED' } }] }]
  await page.clock.runFor(2100)
  await node(page, 'child').locator('.dependency-workflow-tile').click()
  const inspector = page.getByRole('region', { name: 'Details for Child', exact: true })
  await expect(inspector.locator('.dependency-task-list tbody > tr')).toHaveCount(2)
  return { state, requests, inspector }
}

test('Tasks keeps a skipped job and its plan after the workflow plan finishes blocked', async ({ page }) => {
  const state = await executionPlansFixture(page)
  const skipped = { jobId: 'job', status: 'SKIPPED', runId: 'skipped-request', cascadeId: executionPlanId, planNumber: 20 }
  const run = { status: 'BLOCKED', runId: 'skipped-request', cascadeId: executionPlanId, planNumber: 20, jobs: [skipped] }
  state.monitorRows = [{ WORKFLOW_ID: 'child', source: 'POSTGRES', requests: [{ ...run, planStatus: 'RUNNING' }],
    planning: { status: 'BLOCKED' }, run, lastResult: { status: 'SUCCESS' },
    jobs: [{ JOB_ID: 'job', run: { status: 'SUCCESS', runId: 'previous-run' }, lastResult: { status: 'SUCCESS' } }] }]
  await page.clock.runFor(2100)
  await node(page, 'child').locator('.dependency-workflow-tile').click()
  const inspector = page.getByRole('region', { name: 'Details for Child', exact: true })
  const row = inspector.locator('.dependency-task-list tbody > tr')
  await expect(row.locator('td').nth(3)).toHaveText('↷SKIPPED')
  state.monitorRows[0].requests = []
  await page.clock.runFor(2100)
  await expect(row.locator('td').nth(3)).toHaveText('↷SKIPPED')
  await expect(row.locator('td').nth(4)).toHaveText('Plan 20')
  await page.reload()
  await node(page, 'child').locator('.dependency-workflow-tile').click()
  await expect(row.locator('td').nth(3)).toHaveText('↷SKIPPED')
  await row.getByRole('button', { name: `View execution plan ${executionPlanId}`, exact: true }).click()
  await expect(inspector.locator('.dm-plan-id')).toBeVisible()
  expect(state.actions).toEqual([])
  expect(state.errors).toEqual([])
})

test('Tasks shows one job row per active execution plan with independent statuses and removes finished plans', async ({ page }) => {
  const { state, requests, inspector } = await activeTaskPlansFixture(page)
  await expect(inspector.getByRole('columnheader', { name: 'Execution plan', exact: true })).toBeVisible()
  const first = inspector.locator(`.dependency-task-list tr[data-plan-id="${executionPlanId}"]`)
  const second = inspector.locator(`.dependency-task-list tr[data-plan-id="${completedPlanId}"]`)
  await expect(first).toContainText('Assigned job')
  await expect(first.locator('td').nth(3)).toContainText('STARTED')
  await expect(second).toContainText('Assigned job')
  await expect(second.locator('td').nth(3)).toContainText('PLANNED')
  await expect(first.locator('td').nth(4)).toHaveText(executionPlanId)
  await expect(second.locator('td').nth(4)).toHaveText(completedPlanId)
  expect(state.planReads).toEqual([])
  await second.getByRole('button', { name: 'Assigned job', exact: true }).click()
  await expect(inspector.getByRole('complementary', { name: 'Job details for Assigned job', exact: true })).toBeVisible()
  await expect(second).toHaveClass('is-selected')
  await expect(first).not.toHaveClass('is-selected')
  const before = await canvasState(page)
  requests[0].jobs[0].status = 'SUCCESS'
  await page.clock.runFor(2100)
  await expect(first.locator('td').nth(3)).toContainText('SUCCEEDED')
  await expect(second.locator('td').nth(3)).toContainText('PLANNED')
  await expect(inspector.locator('.dependency-task-list tbody > tr')).toHaveCount(2)
  await page.setViewportSize({ width: 390, height: 844 })
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
  await page.screenshot({ path: test.info().outputPath('dependency-tasks-plan-rows-mobile.png'), fullPage: true })
  await page.setViewportSize({ width: 1680, height: 1120 })
  requests[0].planStatus = 'SUCCESS'
  await page.clock.runFor(2100)
  await expect(first).toHaveCount(0)
  await expect(inspector.locator('.dependency-task-list tbody > tr')).toHaveCount(1)
  requests[1].planStatus = 'SUCCESS'
  state.monitorRows[0].planning.status = 'NO PLAN'
  state.monitorRows[0].jobs[0] = { JOB_ID: 'job', run: { status: 'IDLE' }, lastResult: { status: 'SUCCESS' } }
  await page.clock.runFor(2100)
  const remaining = inspector.locator('.dependency-task-list tbody > tr')
  await expect(remaining).toHaveCount(1)
  await expect(remaining.locator('td').nth(4)).toHaveText('—')
  await expect(remaining.locator('td').nth(3)).toContainText('SUCCESS')
  expect((await canvasState(page)).positions).toEqual(before.positions)
  expect(state.actions).toEqual([])
  expect(state.submissions).toEqual([])
  expect(state.errors).toEqual([])
})

test('Tasks execution plan link opens the exact plan beside its history list', async ({ page }) => {
  const { state, inspector } = await activeTaskPlansFixture(page)
  await inspector.locator(`tr[data-plan-id="${completedPlanId}"]`).getByRole('button', { name: 'Assigned job', exact: true }).click()
  await expect(inspector.getByRole('complementary', { name: 'Job details for Assigned job', exact: true })).toBeVisible()
  await expect(inspector.getByRole('tab', { name: 'Tasks', exact: true })).toHaveAttribute('aria-selected', 'true')
  await inspector.locator('.dependency-task-list').getByRole('button', { name: `View execution plan ${completedPlanId}`, exact: true }).click()
  await expect(inspector.getByRole('tab', { name: 'Execution plans', exact: true })).toHaveAttribute('aria-selected', 'true')
  await expect(inspector.locator('.dm-plan-id')).toHaveText('Plan ' + completedPlanId)
  await expect(inspector.locator('.run-plan')).toContainText('Original Child name')
  await expect(inspector.locator('.dependency-plan-list')).toBeVisible()
  expect(state.planReads.some(path => path.includes('workflowId=child'))).toBe(true)
  await expect(page.getByRole('dialog')).toHaveCount(0)
  expect(state.planWrites).toEqual([])
  expect(state.actions).toEqual([])
  expect(state.errors).toEqual([])
})

for (const source of ['POSTGRES', 'SNOWFLAKE']) {
  test(`dependency execution log shows SQL history and DBT events for the selected job in ${source}`, async ({ page }) => {
    await page.clock.install({ time: new Date('2026-12-15T10:00:00Z') })
    const state = await setup(page, source, [...initialRows,
      { ...base, id: 'sql-assigned', workflowId: 'child', name: 'SQL job', jobId: 'sql', parentId: 'assigned', trigger: 'DEP' }
    ], null, { jobs: [{ JOB_ID: 'job', JOB_NAME: 'DBT job', JOB_TYPE: 'DBT' }, { JOB_ID: 'sql', JOB_NAME: 'SQL job', JOB_TYPE: 'SQL' }],
      monitorRows: [{ WORKFLOW_ID: 'child', source, run: { status: 'RUNNING' }, jobs: [
        { JOB_ID: 'job', run: { runId: 'dbt-run', status: 'RUNNING' } }, { JOB_ID: 'sql', run: { runId: 'sql-run', status: 'SUCCESS' } }
      ] }] })
    let status = 'RUNNING'
    const reads = []
    const longMessage = 'Complete DBT diagnostic output. '.repeat(20)
    await page.route('**/api/orchestration/**/log?**', route => {
      const url = new URL(route.request().url()), jobId = url.searchParams.get('jobId')
      reads.push(url.pathname + url.search)
      return route.fulfill({ json: { ok: true, runId: jobId === 'sql' ? 'sql-run' : 'dbt-run',
        history: { WORKFLOW_TYPE: jobId === 'sql' ? 'SQL' : 'DBT', STATUS: jobId === 'sql' ? 'SUCCESS' : status, PAYLOAD_MESSAGE: 'SQL completed: 42 rows updated.' },
        runLog: [{ LOG_DTTM: '2026-12-15T10:00:00Z', JOB_NAME: 'DBT job', ORIGIN: 'dbt', TYPE: 'INFO', MESSAGE: longMessage }],
        warnings: {}, snowflakeLogs: { shared: source === 'POSTGRES' } } })
    })
    await node(page, 'child').locator('.dependency-workflow-tile').click()
    const inspector = page.getByRole('region', { name: 'Details for Child', exact: true })
    await inspector.getByRole('button', { name: 'SQL job', exact: true }).click()
    expect(reads).toEqual([])
    await inspector.getByRole('tab', { name: 'Execution log', exact: true }).click()
    await expect(inspector.locator('.dependency-task-list')).toBeVisible()
    await expect(inspector.getByRole('complementary', { name: 'Execution log for SQL job', exact: true })).toBeVisible()
    await expect(inspector).toContainText('SQL completed: 42 rows updated.')
    await expect(inspector.locator('.dependency-execution-log').getByRole('table')).toHaveCount(0)
    expect(reads[0]).toContain(source === 'POSTGRES' ? '/runs/sql-run/log?jobId=sql&snowflake=false' : 'runId=sql-run&jobId=sql')
    const dbtRow = inspector.locator('.dependency-task-list tbody > tr').filter({ has: page.getByRole('button', { name: 'DBT job', exact: true }) })
    await dbtRow.getByRole('button', { name: 'View execution log for DBT job', exact: true }).click()
    const logPanel = inspector.getByRole('complementary', { name: 'Execution log for DBT job', exact: true })
    await expect(logPanel.getByRole('table')).toContainText('Complete DBT diagnostic output.')
    await expect(inspector.getByRole('complementary', { name: /^Job details for/ })).toHaveCount(0)
    await expect(inspector.getByRole('columnheader', { name: /JOB NAME/ })).toHaveCount(0)
    for (const column of ['LOG DTTM', 'ORIGIN', 'TYPE', 'MESSAGE']) await expect(inspector.getByRole('columnheader', { name: new RegExp(column) })).toBeVisible()
    expect(reads.at(-1)).toContain('jobId=job')
    if (source === 'POSTGRES') await expect(inspector).toContainText('Event log rows are shared')
    await inspector.getByRole('button', { name: 'View', exact: true }).click()
    await expect(page.getByRole('dialog')).toContainText(longMessage.trim())
    await page.getByRole('dialog').getByRole('button', { name: 'Close', exact: true }).click()
    const paused = reads.length
    await dbtRow.locator('td').nth(1).click()
    await expect(inspector.getByRole('complementary', { name: 'Job details for DBT job', exact: true })).toBeVisible()
    await expect(logPanel).toHaveCount(0)
    await page.clock.runFor(5100)
    expect(reads.length).toBe(paused)
    await dbtRow.getByRole('button', { name: 'View execution log for DBT job', exact: true }).focus()
    await page.keyboard.press('Enter')
    await expect(logPanel.getByRole('table')).toContainText('Complete DBT diagnostic output.')
    const before = reads.length
    await page.clock.runFor(5100)
    await expect.poll(() => reads.length).toBeGreaterThan(before)
    status = 'SUCCESS'
    await page.clock.runFor(5100)
    await expect(inspector.locator('.dependency-log-summary')).toContainText('SUCCESS')
    const finished = reads.length
    await page.clock.runFor(11000)
    expect(reads.length).toBe(finished)
    await page.screenshot({ path: test.info().outputPath(`dependency-execution-log-${source}-desktop.png`), fullPage: true })
    await page.setViewportSize({ width: 390, height: 844 })
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
    await expect(inspector.getByRole('tab', { name: 'Execution log', exact: true })).toBeInViewport()
    await logPanel.scrollIntoViewIfNeeded()
    await page.screenshot({ path: test.info().outputPath(`dependency-execution-log-${source}.png`), fullPage: true })
    await dbtRow.getByRole('button', { name: 'DBT job', exact: true }).click()
    await expect(inspector.getByRole('complementary', { name: 'Job details for DBT job', exact: true })).toBeVisible()
    await page.clock.runFor(5100)
    expect(reads.length).toBe(finished)
    expect(state.actions).toEqual([])
    expect(state.submissions).toEqual([])
    expect(state.errors).toEqual([])
  })
}

test('dependency execution log keeps the selected plan run after it finishes', async ({ page }) => {
  const { state, requests, inspector } = await activeTaskPlansFixture(page)
  const reads = []
  await page.route('**/api/orchestration/task-engine/workflows/*/runs/*/log?**', route => {
    reads.push(route.request().url())
    return route.fulfill({ json: { ok: true, runId: 'run-' + completedPlanId, history: { STATUS: 'RUNNING', WORKFLOW_TYPE: 'SQL', ERROR_MESSAGE: 'Selected plan SQL message' } } })
  })
  const selectedRow = inspector.locator(`tr[data-plan-id="${completedPlanId}"]`)
  await selectedRow.getByRole('button', { name: 'View execution log for Assigned job', exact: true }).click()
  await expect(inspector.getByRole('tab', { name: 'Tasks', exact: true })).toHaveAttribute('aria-selected', 'true')
  const logPanel = inspector.getByRole('complementary', { name: 'Execution log for Assigned job', exact: true })
  await expect(logPanel).toBeVisible()
  const rowBox = await selectedRow.boundingBox(), logBox = await logPanel.boundingBox()
  expect(logBox.x).toBeGreaterThanOrEqual(rowBox.x + rowBox.width - 1)
  await expect(inspector).toContainText('Selected plan SQL message')
  expect(reads[0]).toContain(`/runs/run-${completedPlanId}/log?jobId=job`)
  requests[1].planStatus = 'SUCCESS'
  await page.clock.runFor(6100)
  await expect(inspector).toContainText('Selected plan SQL message')
  expect(reads.every(url => url.includes(`/runs/run-${completedPlanId}/log?jobId=job`))).toBe(true)
  expect(state.errors).toEqual([])
})

test('dependency execution log handles missing history and retries unavailable logs', async ({ page }) => {
  const state = await setup(page, 'POSTGRES', initialRows, null, { jobs: [{ JOB_ID: 'job', JOB_TYPE: 'DBT' }] })
  const historyReads = []
  let runs = [], unavailable = true
  await page.route('**/api/orchestration/task-engine/history?**', route => {
    historyReads.push(new URL(route.request().url()))
    return route.fulfill({ json: { ok: true, runs } })
  })
  await page.route('**/api/orchestration/task-engine/workflows/*/runs/*/log?**', route => unavailable
    ? route.fulfill({ status: 503, json: { error: 'Log temporarily unavailable' } })
    : route.fulfill({ json: { ok: true, runId: 'latest-run', history: { STATUS: 'SUCCESS', WORKFLOW_TYPE: 'DBT' }, runLog: [], warnings: { runLog: 'Snowflake connection is unavailable' } } }))
  await node(page, 'child').locator('.dependency-workflow-tile').click()
  const inspector = page.getByRole('region', { name: 'Details for Child', exact: true })
  await inspector.getByRole('tab', { name: 'Execution log', exact: true }).click()
  await expect(inspector).toContainText('No execution log for this job yet.')
  expect(Object.fromEntries(historyReads[0].searchParams)).toMatchObject({ workflowId: 'child', jobId: 'job', days: '0', limit: '1' })
  runs = [{ runId: 'latest-run' }]
  await inspector.getByRole('button', { name: 'Refresh log', exact: true }).click()
  await expect(inspector.getByRole('alert')).toContainText('Log temporarily unavailable')
  unavailable = false
  await inspector.getByRole('button', { name: 'Refresh log', exact: true }).click()
  await expect(inspector.getByRole('alert').filter({ hasText: 'Event log is unavailable: Snowflake connection is unavailable' })).toBeVisible()
  await expect(inspector.getByRole('alert').filter({ hasText: 'Log temporarily unavailable' })).toBeVisible()
  await expect(inspector).toContainText('No rows found for this run.')
  expect(state.errors).toEqual([])
})

async function coloredPlansFixture(page, rows = initialRows) {
  const state = await executionPlansFixture(page, 'POSTGRES', rows)
  state.plans[0].planNumber = 2
  state.plans[1].planNumber = 1
  state.plans[2].planNumber = 3
  state.plans[1].active = true
  state.plans[1].status = 'QUEUED'
  const request = plan => ({ cascadeId: plan.id, planNumber: plan.planNumber, planStatus: plan.status,
    status: 'WAITING', runId: 'run-' + plan.id, jobs: [] })
  state.monitorRows = [
    { WORKFLOW_ID: 'a', requests: [request(state.plans[0])] },
    { WORKFLOW_ID: 'child', requests: [request(state.plans[0]), request(state.plans[1])] }
  ]
  await page.clock.runFor(2100)
  await expect(node(page, 'child').getByRole('button', { name: 'Open plan 1 for Child', exact: true })).toBeVisible()
  return state
}

test('colored workflow markers open exact plans with stable colors across workflows and refreshes', async ({ page }) => {
  const state = await coloredPlansFixture(page)
  const child = node(page, 'child'), parent = node(page, 'a')
  await expect(child.locator('.dependency-plan-marker')).toHaveCount(2)
  await expect(child.locator('.dependency-plan-marker')).toHaveText(['', ''])
  await expect(child.locator('.dependency-plan-swatch').first()).toHaveCSS('width', '22px')
  await expect(child.locator('.dependency-plan-swatch').first()).toHaveCSS('height', '22px')
  await expect(parent.locator('.dependency-plan-marker')).toHaveCount(1)
  const marker = child.getByRole('button', { name: 'Open plan 2 for Child', exact: true })
  const color = await marker.locator('.dependency-plan-swatch').evaluate(element => getComputedStyle(element).backgroundColor)
  await expect(parent.locator('.dependency-plan-swatch')).toHaveCSS('background-color', color)
  const before = await position(child)
  await child.getByRole('button', { name: 'Open plan 1 for Child', exact: true }).click()
  const inspector = page.getByRole('region', { name: 'Details for Child', exact: true })
  await expect(inspector.getByRole('tab', { name: 'Execution plans', exact: true })).toHaveAttribute('aria-selected', 'true')
  await expect(inspector.locator('.dm-plan-id')).toHaveText('Plan 1')
  await expect(inspector.locator('.run-plan')).toContainText('Original Child name')
  expect(await position(child)).toEqual(before)
  await child.getByRole('button', { name: 'Open plan 2 for Child', exact: true }).focus()
  await page.keyboard.press('Enter')
  await expect(inspector.locator('.dm-plan-id')).toHaveText('Plan 2')
  await expect(inspector.locator('.run-plan')).toContainText('Parent A snapshot')
  await page.clock.runFor(6500)
  await expect(child.locator('.dependency-plan-marker')).toHaveCount(2)
  await expect(marker.locator('.dependency-plan-swatch')).toHaveCSS('background-color', color)
  await inspector.getByRole('tab', { name: 'Tasks', exact: true }).click()
  await child.getByRole('button', { name: 'Open plan 2 for Child', exact: true }).click()
  await expect(inspector.getByRole('tab', { name: 'Execution plans', exact: true })).toHaveAttribute('aria-selected', 'true')
  expect(state.planWrites).toEqual([])
  expect(state.layoutSubmissions).toEqual([])
  expect(state.errors).toEqual([])
  await page.screenshot({ path: test.info().outputPath('colored-workflow-plans.png'), fullPage: true })
})

test('combined executions are identified while planned and running and remain in saved plan details', async ({ page }) => {
  const state = await coloredPlansFixture(page)
  const child = node(page, 'child')
  // Two plan markers alone do not mean their executions have been combined.
  await expect(child.locator('.dependency-combined-execution')).toHaveCount(0)
  const combined = { planCount: 2, plans: state.plans.slice(0, 2).map(plan => ({ id: plan.id, planNumber: plan.planNumber })) }
  for (const plan of state.plans.slice(0, 2)) plan.nodes.find(node => node.workflowId === 'child').combinedExecution = combined
  state.monitorRows[1].requests = state.monitorRows[1].requests.map(request => ({ ...request, combinedExecution: combined,
    actualRunId: null, jobs: [{ jobId: 'job', status: 'PENDING', runId: 'job-' + request.cascadeId }] }))
  await page.clock.runFor(2500)
  await expect(child.locator('.dependency-combined-execution')).toHaveText('(combined execution)')
  await expect(node(page, 'a').locator('.dependency-combined-execution')).toHaveCount(0)
  await expect(child.getByRole('button', { name: 'Open plan 1 for Child', exact: true })).toHaveAttribute('title', /combined execution/)
  await child.locator('.dependency-workflow-tile').click()
  const inspector = page.getByRole('region', { name: 'Details for Child', exact: true })
  const tasks = inspector.locator('.dependency-task-list tbody > tr')
  await expect(tasks).toHaveCount(2)
  for (const task of await tasks.all()) await expect(task.locator('td').nth(4)).toContainText('(combined execution)')
  state.monitorRows[1].requests = state.monitorRows[1].requests.map(request => ({ ...request, status: 'RUNNING', actualRunId: 'shared-run',
    jobs: request.jobs.map(job => ({ ...job, status: 'RUNNING' })) }))
  await page.clock.runFor(2500)
  await expect(child.locator('.dependency-combined-execution')).toBeVisible()
  await child.getByRole('button', { name: 'Open plan 1 for Child', exact: true }).click()
  await expect(inspector.locator('.run-plan-heading').filter({ hasText: 'Original Child name' })).toContainText('(combined execution)')
  await inspector.locator('.run-plan-heading').filter({ hasText: 'Original Child name' }).click()
  await expect(inspector.locator('.run-plan-details').getByText(/Plans .* share one workflow execution\./)).toBeVisible()
  await page.screenshot({ path: test.info().outputPath('combined-workflow-execution.png'), fullPage: true })
  for (const plan of state.plans.slice(0, 2)) { plan.status = 'SUCCESS'; plan.active = false }
  state.monitorRows[1].requests = []
  await page.clock.runFor(2500)
  await expect(child.locator('.dependency-combined-execution')).toHaveCount(0)
  await expect(inspector.locator('.run-plan-heading').filter({ hasText: 'Original Child name' })).toContainText('(combined execution)')
  expect(state.planWrites).toEqual([])
  expect(state.actions).toEqual([])
  expect(state.errors).toEqual([])
})

test('colored squares highlight shared workflows without adding connection lines', async ({ page }) => {
  const rows = [...initialRows.map(row => row.id === 'child' ? { ...row, parentId: 'a', trigger: 'DEP' } : row),
    { ...base, id: 'child-b', workflowId: 'child', name: 'Child', parentId: 'b', trigger: 'DEP' },
    { ...base, id: 'next', workflowId: 'next', name: 'Next workflow', parentId: 'child', trigger: 'DEP' }]
  const state = await coloredPlansFixture(page, rows)
  const request = (plan, id, parents = []) => ({ cascadeId: plan.id, planNumber: plan.planNumber, planStatus: plan.status,
    status: 'WAITING', executionId: id + '-' + plan.id, parentExecutionIds: parents.map(parent => parent + '-' + plan.id), jobs: [] })
  const [two, one] = state.plans
  state.monitorRows = [
    { WORKFLOW_ID: 'a', requests: [request(two, 'a')] },
    { WORKFLOW_ID: 'b', requests: [request(one, 'b')] },
    { WORKFLOW_ID: 'child', requests: [request(two, 'child', ['a']), request(one, 'child', ['b'])] },
    { WORKFLOW_ID: 'next', requests: [request(two, 'next', ['child']), request(one, 'next', ['child'])] }
  ]
  await page.clock.runFor(2500)
  const legend = page.getByRole('region', { name: 'Active plan colors', exact: true })
  await expect(legend.getByRole('button', { name: 'Highlight plan 1', exact: true })).toContainText('3 workflows')
  const aLine = page.locator('.react-flow__edge[data-id="child"] .react-flow__edge-path')
  const bLine = page.locator('.react-flow__edge[data-id="child-b"] .react-flow__edge-path')
  await expect(page.locator('.dependency-plan-line')).toHaveCount(0)
  await expect(page.locator('.react-flow__edge-path')).toHaveCount(3)
  await expect(aLine).toHaveCSS('stroke', 'rgb(154, 156, 165)')
  await expect(aLine).toHaveCSS('stroke-dasharray', 'none')
  const parentAColor = await node(page, 'a').locator('.dependency-plan-swatch').evaluate(element => getComputedStyle(element).backgroundColor)
  const parentBColor = await node(page, 'b').locator('.dependency-plan-swatch').evaluate(element => getComputedStyle(element).backgroundColor)
  expect(parentAColor).not.toEqual(parentBColor)
  await expect(node(page, 'child').locator('.dependency-plan-swatch')).toHaveCount(2)
  await node(page, 'a').getByRole('button', { name: 'Open plan 2 for Parent A', exact: true }).hover()
  await expect(node(page, 'b')).toHaveCSS('opacity', '0.25')
  await expect(node(page, 'child')).toHaveCSS('opacity', '1')
  await expect(bLine).toHaveCSS('opacity', '0.12')
  await legend.getByRole('button', { name: 'Highlight plan 1', exact: true }).focus()
  await page.keyboard.press('Enter')
  await page.mouse.move(0, 0)
  await expect(node(page, 'a')).toHaveCSS('opacity', '0.25')
  await expect(node(page, 'b')).toHaveCSS('opacity', '1')
  await legend.getByRole('button', { name: 'Show all plans', exact: true }).click()
  await expect(node(page, 'a')).toHaveCSS('opacity', '1')
  await expect(node(page, 'b')).toHaveCSS('opacity', '1')
  await expect(bLine).toHaveCSS('opacity', '1')
  await page.screenshot({ path: test.info().outputPath('overlapping-plan-colors.png'), fullPage: true })
  // Once a selected plan completes, focus clears without changing another plan's color.
  await legend.getByRole('button', { name: 'Highlight plan 2', exact: true }).click()
  state.monitorRows = state.monitorRows.map(row => ({ ...row, requests: row.requests.filter(plan => plan.cascadeId !== two.id) }))
  await page.clock.runFor(2500)
  await expect(legend.getByRole('button', { name: 'Highlight plan 2', exact: true })).toHaveCount(0)
  await expect(node(page, 'b')).toHaveCSS('opacity', '1')
  await expect(legend.getByRole('button', { name: 'Show all plans', exact: true })).toHaveCount(0)
  expect(state.layoutSubmissions).toEqual([])
  expect(state.actions).toEqual([])
  expect(state.errors).toEqual([])
})

test('completed plans leave the workflow markers but remain accessible with recorded decisions in plan history', async ({ page }) => {
  const state = await coloredPlansFixture(page)
  await node(page, 'child').getByRole('button', { name: 'Open plan 1 for Child', exact: true }).click()
  const inspector = page.getByRole('region', { name: 'Details for Child', exact: true })
  state.plans[1].active = false; state.plans[1].status = 'SUCCESS'
  state.monitorRows[1].requests = state.monitorRows[1].requests.filter(plan => plan.planNumber !== 1)
  await page.clock.runFor(2500)
  await expect(node(page, 'child').locator('.dependency-plan-marker')).toHaveCount(1)
  await expect(node(page, 'child').getByRole('button', { name: 'Open plan 2 for Child', exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Show all plans', exact: true })).toHaveCount(0)
  await expect(inspector.locator('.dm-plan-id')).toHaveText('Plan 1')
  await inspector.getByRole('button', { name: 'Plan history', exact: true }).click()
  const history = inspector.getByRole('region', { name: 'Plan history', exact: true })
  await expect(history.getByRole('button', { name: 'Open plan 1', exact: true })).toBeVisible()
  await history.getByRole('button', { name: 'Decision history for plan 1', exact: true }).click()
  await expect(inspector.getByRole('tab', { name: 'Decision history', exact: true })).toHaveAttribute('aria-selected', 'true')
  await expect(inspector.locator('.dm-decision-table')).toContainText('Parent result is too old')
  await history.getByRole('combobox', { name: 'Plan status', exact: true }).selectOption('ACTIVE')
  await expect(history.getByRole('button', { name: 'Open plan 1', exact: true })).toHaveCount(0)
  await expect(history.getByRole('button', { name: 'Open plan 2', exact: true })).toBeVisible()
  await history.getByRole('combobox', { name: 'Plan status', exact: true }).selectOption('')
  await history.getByRole('searchbox', { name: 'Search plans', exact: true }).fill('1')
  await history.getByRole('button', { name: 'Search', exact: true }).click()
  await expect(history.getByRole('button', { name: 'Open plan 1', exact: true })).toBeVisible()
  await expect(history.getByRole('button', { name: 'Open plan 2', exact: true })).toHaveCount(0)
  expect(state.actions).toEqual([])
  expect(state.planWrites).toEqual([])
  expect(state.errors).toEqual([])
})

test('workflow plan history pages through saved plans and opens historical decisions after a page reload', async ({ page }) => {
  const state = await coloredPlansFixture(page)
  state.plans.push(...Array.from({ length: 22 }, (_, index) => ({ ...state.plans[1], id: 'older-' + index,
    planNumber: 20 + index, name: 'Historical plan ' + index, status: 'SUCCESS', active: false })))
  let inspector = await openDependencyPlans(page)
  await inspector.getByRole('button', { name: 'Plan history', exact: true }).click()
  let history = inspector.getByRole('region', { name: 'Plan history', exact: true })
  await expect(history.getByRole('button', { name: 'Open plan 1', exact: true })).toBeVisible()
  await expect(history.getByRole('button', { name: 'Open plan 41', exact: true })).toHaveCount(0)
  await history.getByRole('button', { name: 'Older plans', exact: true }).click()
  await expect(history.getByRole('button', { name: 'Open plan 41', exact: true })).toBeVisible()
  await history.getByRole('button', { name: 'Decision history for plan 41', exact: true }).click()
  await expect(inspector.locator('.dm-plan-id')).toHaveText('Plan 41')
  await expect(inspector.getByRole('tab', { name: 'Decision history', exact: true })).toHaveAttribute('aria-selected', 'true')
  await expect(inspector.locator('.dm-decision-table')).toContainText('Parent result is too old')
  await page.reload()
  inspector = await openDependencyPlans(page)
  await inspector.getByRole('button', { name: 'Plan history', exact: true }).click()
  history = inspector.getByRole('region', { name: 'Plan history', exact: true })
  await history.getByRole('button', { name: 'Older plans', exact: true }).click()
  await history.getByRole('button', { name: 'Open plan 41', exact: true }).click()
  await expect(inspector.locator('.dm-plan-id')).toHaveText('Plan 41')
  expect(state.planWrites).toEqual([])
  expect(state.errors).toEqual([])
})


test('Execution plans lists the latest ten workflow plans with dates and outcomes and opens selections on the right', async ({ page }) => {
  const state = await executionPlansFixture(page)
  state.plans[0].planNumber = 20
  state.plans[1].planNumber = 19
  state.plans.splice(2, 0, ...Array.from({ length: 10 }, (_, index) => ({ ...state.plans[1],
    id: 'completed-' + index, planNumber: 18 - index, status: index === 0 ? 'FAILED' : 'SUCCESS' })))
  const inspector = await openDependencyPlans(page)
  const list = inspector.locator('.dependency-plan-list')
  const rows = list.locator('.dependency-recent-plans tbody tr')
  await expect(rows).toHaveCount(10)
  await expect(rows.first()).toContainText('Plan 20')
  await expect(rows.last()).toContainText('Plan 11')
  await expect(rows.nth(1)).toContainText('2026-12-13 10:00:00')
  await expect(rows.nth(1)).toContainText('2026-12-13 10:05:00')
  await expect(rows.nth(2)).toContainText('FAILED')
  await expect(list).not.toContainText('Parent B only')
  await list.getByRole('button', { name: 'Open plan 18', exact: true }).focus()
  await page.keyboard.press('Enter')
  await expect(inspector.locator('.dm-plan-id')).toHaveText('Plan 18')
  await expect(list.getByRole('button', { name: 'Open plan 18', exact: true })).toHaveAttribute('aria-pressed', 'true')
  const left = await list.boundingBox(), right = await inspector.locator('.dependency-plan-details').boundingBox()
  expect(right.x).toBeGreaterThanOrEqual(left.x + left.width - 1)
  state.plans.unshift({ ...state.plans[0], id: 'newest-plan', planNumber: 21 })
  await page.clock.runFor(5500)
  await expect(rows.first()).toContainText('Plan 21')
  await expect(inspector.locator('.dm-plan-id')).toHaveText('Plan 18')
  await page.screenshot({ path: test.info().outputPath('latest-ten-plans.png'), fullPage: true })
  expect(state.planWrites).toEqual([])
  expect(state.errors).toEqual([])
})

test('Tasks retains the completed job plan when its workflow has no active plans', async ({ page }) => {
  const state = await executionPlansFixture(page)
  state.plans[1].planNumber = 19
  state.monitorRows = [{ WORKFLOW_ID: 'child', requests: [], planning: { status: 'NO PLAN' },
    jobs: [{ JOB_ID: 'job', run: { status: 'SUCCESS', runId: 'finished-job-run', cascadeId: completedPlanId, planNumber: 19 } }] }]
  await page.clock.runFor(2100)
  await node(page, 'child').locator('.dependency-workflow-tile').click()
  const inspector = page.getByRole('region', { name: 'Details for Child', exact: true })
  const row = inspector.locator('.dependency-task-list tbody tr')
  await expect(row.locator('td').nth(3)).toContainText('SUCCESS')
  await expect(row.locator('td').nth(4)).toHaveText('Plan 19')
  await row.getByRole('button', { name: `View execution plan ${completedPlanId}`, exact: true }).click()
  await expect(inspector.locator('.dm-plan-id')).toHaveText('Plan 19')
  await expect(inspector.locator('.run-plan')).toContainText('Original Child name')
  await inspector.getByRole('tab', { name: 'Tasks', exact: true }).click()
  state.monitorRows[0].jobs[0].run = { status: 'NO RUN' }
  await page.clock.runFor(2100)
  await expect(row.locator('td').nth(4)).toHaveText('—')
  expect(state.planWrites).toEqual([])
  expect(state.actions).toEqual([])
  expect(state.errors).toEqual([])
})


const autoSaved = page => expect(page.locator('.dependency-save-status')).toHaveText('Live · All changes saved')
for (const source of ['POSTGRES', 'SNOWFLAKE']) {
  test(`live dependency configuration autosaves moves and undo without changing rules in ${source}`, async ({ page }) => {
    const state = await setup(page, source)
    const before = await canvasState(page)
    await expect(page.getByRole('button', { name: 'Undo', exact: false })).toBeDisabled()
    await expect(page.getByRole('button', { name: 'Save changes', exact: true })).toHaveCount(0)
    await moveWorkflow(page, 'a', 65, 20)
    await expect.poll(() => state.layoutSubmissions.length).toBe(1)
    await autoSaved(page)
    expect((await canvasState(page)).viewport).toEqual(before.viewport)
    await page.getByRole('button', { name: 'Undo', exact: false }).click()
    await expect.poll(() => state.layoutSubmissions.length).toBe(2)
    await autoSaved(page)
    expect((await canvasState(page)).positions).toEqual(before.positions)
    expect((await canvasState(page)).viewport).toEqual(before.viewport)
    await expect(page.getByRole('button', { name: 'Undo', exact: false })).toBeDisabled()
    expect(state.submissions).toEqual([])
    expect(state.errors).toEqual([])
  })
}

test('live dependency configuration shares edits across users and undo preserves the other user’s work and camera', async ({ page, browser }) => {
  const shared = { layouts: {}, live: true }
  const alice = await setup(page, 'POSTGRES', initialRows, shared, { revision: 1 })
  const context = await browser.newContext({ viewport: { width: 1680, height: 1120 } })
  const bobPage = await context.newPage()
  try {
    const bob = await setup(bobPage, 'POSTGRES', initialRows, shared, { revision: 1 })
    const before = await canvasState(page)
    await node(bobPage, 'child').locator('.dependency-workflow-tile').click()
    const inspector = bobPage.getByRole('region', { name: 'Details for Child', exact: true })
    const bobCamera = (await canvasState(bobPage)).viewport
    await moveWorkflow(page, 'a', 55, 20)
    await expect.poll(() => alice.layoutSubmissions.length).toBe(1)
    const moved = (await canvasState(page)).positions.a
    await expect.poll(async () => (await canvasState(bobPage)).positions.a).toEqual(moved)
    await expect(inspector).toBeVisible()
    expect((await canvasState(bobPage)).viewport).toEqual(bobCamera)
    await addNote(bobPage, 'Bob shared note', 'Green')
    await expect.poll(() => bob.layoutSubmissions.length).toBe(1)
    await expect(page.locator('.dependency-note-text')).toHaveText('Bob shared note')
    await page.getByRole('button', { name: 'Undo', exact: false }).click()
    await autoSaved(page)
    await expect.poll(async () => (await canvasState(page)).positions.a).toEqual(before.positions.a)
    await expect(page.locator('.dependency-note-text')).toHaveText('Bob shared note')
    await expect.poll(async () => (await canvasState(bobPage)).positions.a).toEqual(before.positions.a)
    expect(shared.layouts.POSTGRES.layout.notes[0].text).toBe('Bob shared note')
    expect(alice.errors).toEqual([]); expect(bob.errors).toEqual([])
  } finally { await context.close() }
})

test('live dependency configuration automatically shares connection rules and undo is saved', async ({ page, browser }) => {
  const shared = { layouts: {}, live: true }
  const alice = await setup(page, 'POSTGRES', initialRows, shared, { revision: 1 })
  const context = await browser.newContext({ viewport: { width: 1680, height: 1120 } })
  const bobPage = await context.newPage()
  try {
    const bob = await setup(bobPage, 'POSTGRES', initialRows, shared, { revision: 1 })
    await connect(page, 'child', 'a')
    await page.getByRole('dialog').getByRole('button', { name: 'Add connection', exact: true }).click()
    await expect.poll(() => alice.submissions.length).toBe(1)
    await autoSaved(page)
    await expect(bobPage.locator('.react-flow__edge[data-id="child"]')).toBeVisible()
    await page.getByRole('button', { name: 'Undo', exact: false }).click()
    await expect.poll(() => alice.submissions.length).toBe(2)
    await expect(bobPage.locator('.react-flow__edge[data-id="child"]')).toHaveCount(0)
    expect(bob.submissions).toEqual([])
    expect(alice.errors).toEqual([]); expect(bob.errors).toEqual([])
  } finally { await context.close() }
})

test('live dependency configuration retains edits through an autosave failure and retries', async ({ page }) => {
  const state = await setup(page, 'POSTGRES')
  state.rejectLayoutSave = true
  await addNote(page, 'Must survive failure', 'Yellow')
  // Repeated revision rejection leaves the edit visible without overwriting shared data.
  await expect(page.locator('.dependency-note-text')).toHaveText('Must survive failure')
  state.rejectLayoutSave = false
  await expect.poll(() => state.layoutSubmissions.length).toBe(1)
  await autoSaved(page)
  await page.reload()
  await expect(page.locator('.dependency-note-text')).toHaveText('Must survive failure')
  expect(state.errors).toEqual([])
})


test('successful workflow queue notifications expire after five seconds', async ({ page }) => {
  const state = await actionFixture(page)
  await page.clock.install()
  await (await workflowMenu(page)).getByRole('button', { name: 'Run with downstream dependencies', exact: true }).click()
  await expect(page.locator('.od-message')).toContainText('Child queued with downstream dependencies')
  await page.clock.runFor(4500)
  await expect(page.locator('.od-message')).toBeVisible()
  await page.clock.runFor(600)
  await expect(page.locator('.od-message')).toHaveCount(0)
  expect(state.actions.filter(action => action.method === 'POST')).toHaveLength(1)
  expect(state.errors).toEqual([])
})

test('a transient JSON refresh failure recovers silently during initial canvas loading', async ({ page }) => {
  const state = await setup(page, 'POSTGRES', initialRows, null, { invalidLayoutReads: 1 })
  const notice = page.getByRole('alert').filter({ hasText: 'Expected JSON from /api/orchestration/task-engine/configuration/layout (HTTP 502)' })
  await expect(notice).toHaveCount(0)
  await autoSaved(page)
  await expect(node(page, 'child')).toBeVisible()
  await page.clock.install()
  await page.clock.runFor(6500)
  await expect(page.getByRole('alert')).toHaveCount(0)
  expect(state.submissions).toEqual([])
  expect(state.layoutSubmissions).toEqual([])
  expect(state.errors).toEqual([])
})

test('autosave errors stay visible after retry succeeds until dismissed with X', async ({ page }) => {
  const state = await setup(page, 'POSTGRES')
  state.rejectLayoutSave = true
  await addNote(page, 'Keep the error visible')
  const notice = page.getByRole('alert').filter({ hasText: 'Changes are not saved: Layout unavailable' })
  await expect(notice).toBeVisible()
  state.rejectLayoutSave = false
  await notice.getByRole('button', { name: 'Retry', exact: true }).click()
  await autoSaved(page)
  await expect.poll(() => state.layoutSubmissions.length).toBe(1)
  await expect(notice).toBeVisible()
  await notice.getByRole('button', { name: 'Dismiss error', exact: true }).click()
  await expect(page.getByRole('alert')).toHaveCount(0)
  expect(state.layoutSubmissions[0].layout.notes[0].text).toBe('Keep the error visible')
  expect(state.errors).toEqual([])
})


test('an interrupted SPCS connection retries five times before showing a retained error', async ({ page }) => {
  const state = await setup(page, 'POSTGRES')
  await page.clock.install({ time: new Date('2026-12-17T12:00:00Z') })
  await page.clock.pauseAt(new Date('2026-12-17T12:00:01Z'))
  let unavailable = true, attempts = 0
  await page.route('**/api/orchestration/task-engine/configuration', async route => {
    if (unavailable && route.request().method() === 'GET') {
      attempts++
      return route.fulfill({ status: 503, contentType: 'text/plain', body: 'upstream connect error or disconnect/reset before headers. reset reason: connection termination' })
    }
    return route.fallback()
  })
  const notice = page.getByRole('alert').filter({ hasText: 'Service connection interrupted (HTTP 503)' })
  for (let attempt = 1; attempt <= 5; attempt++) {
    await page.clock.runFor(3000)
    await expect.poll(() => attempts).toBe(attempt)
    await expect(notice).toHaveCount(0)
    await expect(node(page, 'child')).toBeVisible()
  }
  await page.clock.runFor(3000)
  await expect.poll(() => attempts).toBe(6)
  await expect(notice).toBeVisible()
  await expect(notice).toContainText('/api/orchestration/task-engine/configuration')
  await expect(notice).not.toContainText('Expected JSON')
  unavailable = false
  await page.clock.runFor(3000)
  await autoSaved(page)
  await expect(notice).toBeVisible()
  await notice.getByRole('button', { name: 'Dismiss error', exact: true }).click()
  await expect(notice).toHaveCount(0)
  expect(state.submissions).toEqual([])
  expect(state.layoutSubmissions).toEqual([])
  expect(state.errors).toEqual([])
})

for (const source of ['POSTGRES', 'SNOWFLAKE']) {
  test(`run status recovers silently from an SPCS 503 and resets its retry budget in ${source}`, async ({ page }) => {
    await page.clock.install({ time: new Date('2026-12-18T12:00:00Z') })
    const state = await setup(page, source, initialRows, null, { monitorRows: [{ WORKFLOW_ID: 'child', source,
      run: { status: 'RUNNING' }, lastResult: { status: 'FAILED' }, jobs: [], requests: [], planning: { status: 'RUNNING' } }] })
    await expect(node(page, 'child').getByRole('img', { name: 'Running', exact: true })).toBeVisible()
    await page.clock.pauseAt(new Date('2026-12-18T12:00:05Z'))
    const before = await canvasState(page)
    const path = source === 'POSTGRES' ? '/api/orchestration/task-engine/monitor' : '/api/orchestration/monitor'
    let unavailable = true, failures = 0
    await page.route(`**${path}`, async route => {
      if (!unavailable) return route.fallback()
      failures++
      return route.fulfill({ status: 503, contentType: 'text/plain', body: 'upstream connect error or disconnect/reset before headers. reset reason: connection termination' })
    })
    for (let outage = 1; outage <= 2; outage++) {
      unavailable = true
      await page.evaluate(() => window.dispatchEvent(new CustomEvent('kumo:realtime', { detail: { type: 'connected' } })))
      await expect.poll(() => failures).toBe(outage)
      const reads = state.monitorRequests
      unavailable = false
      await page.clock.runFor(3100)
      await expect.poll(() => state.monitorRequests).toBe(reads + 1)
      await expect(page.getByRole('alert')).toHaveCount(0)
      expect(await canvasState(page)).toEqual(before)
    }
    expect(state.submissions).toEqual([]); expect(state.layoutSubmissions).toEqual([])
    expect(state.errors).toEqual([])
  })
}
