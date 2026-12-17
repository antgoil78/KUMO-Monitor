import { test, expect } from '@playwright/test'

const prefix = '/api/orchestration/task-engine/configuration'

function configuration() {
  const base = { jobId: null, parentId: null, trigger: null, success: null, warning: null, error: null, sql: '', allow: true, parentMustBeNewer: false }
  const workflows = ['WF1', 'WF2', 'WF3', 'WF4'].map(key => ({ WORKFLOW_ID: key, WORKFLOW_NAME: key, WORKFLOW_GROUP: 'DEPENDENCY TEST',
    IS_ENABLED: true, ALLOW_MANUAL_TRIGGER: true, JOB_EXECUTION_MODE: 'SEQUENTIAL' }))
  const jobs = workflows.map(w => ({ JOB_ID: `${w.WORKFLOW_ID}-sql`, JOB_NAME: `${w.WORKFLOW_NAME} SQL`, JOB_TYPE: 'SQL', JOB_LAYER: 'GENERAL',
    IS_ENABLED: true, SQL_COMMAND: 'SELECT 1', TIMEOUT_SECONDS: 180 }))
  const assignments = workflows.map((w, i) => ({ WORKFLOW_ID: w.WORKFLOW_ID, JOB_ID: jobs[i].JOB_ID, JOB_SEQUENCE: 1, PARENT_WORKFLOW_ID: w.WORKFLOW_ID }))
  const rows = workflows.flatMap((w, i) => [
    { ...base, id: w.WORKFLOW_ID, workflowId: w.WORKFLOW_ID, name: w.WORKFLOW_NAME,
      ...(i ? { parentId: i === 3 ? 'WF2' : 'WF1', trigger: 'DEP', success: true, warning: false, error: false, parentMustBeNewer: true } : {}) },
    { ...base, id: `${w.WORKFLOW_ID}:job:${jobs[i].JOB_ID}`, workflowId: w.WORKFLOW_ID, jobId: jobs[i].JOB_ID, name: jobs[i].JOB_NAME, parentId: w.WORKFLOW_ID, trigger: 'DEP' }
  ])
  rows.push({ ...base, id: 'WF4:parent:WF3', workflowId: 'WF4', name: 'WF4', parentId: 'WF3', trigger: 'DEP', success: true, warning: false, error: false })
  return { ok: true, source: 'PostgreSQL · DEV workflow catalog', configurationStore: 'POSTGRES', catalogScope: 'ALL', revision: 1,
    workflows, jobs, assignments, rows, warnings: [], invalidWorkflows: [], revisions: [{ revision: 1, changed_by: 'IMPORTER', changed_at: '2026-11-23T13:00:00Z' }] }
}

async function setup(page, target = 'orchestrationWorkflow') {
  await page.addInitScript(() => { window.EventSource = class { addEventListener() {} close() {} } })
  let visual = { ok: true, revision: 0, layout: { positions: {}, notes: [] } }
  const state = { data: configuration(), requests: [], mutations: [], errors: [], fail: false, conflict: false }
  page.on('pageerror', error => state.errors.push(error.message))
  await page.route('**/api/**', async route => {
    const req = route.request(), path = new URL(req.url()).pathname
    state.requests.push(path)
    let body = { ok: true }, createdWorkflowId = null
    if (path === '/api/health') body = { ok: true, environment: 'DEV', taskPrototypeEnabled: true, legacyEngineRetired: true }
    if (path === '/api/session') body = { ok: true, userName: 'TESTER', displayName: 'Tester' }
    if (path === `${prefix}/layout` || path === '/api/orchestration/configuration/layout') {
      if (req.method() === 'PUT') visual = { ok: true, revision: visual.revision + 1, layout: req.postDataJSON().layout }
      return route.fulfill({ json: visual })
    }
    if (path.startsWith(prefix)) {
      if (state.fail) return route.fulfill({ status: 503, json: { error: 'Prototype database unavailable' } })
      if (req.method() !== 'GET') {
        const payload = req.postDataJSON()
        state.mutations.push({ path, payload, method: req.method() })
        if (state.conflict) return route.fulfill({ status: 409, json: { error: 'Configuration changed in another editor. Close this dialog and refresh before saving again.' } })
        if (path === prefix) state.data.rows = payload.rows
        if (path.includes('/workflows/') && req.method() !== 'DELETE') {
          const w = state.data.workflows.find(w => w.WORKFLOW_ID === path.split('/').at(-1))
          Object.assign(w, { WORKFLOW_NAME: payload.workflowName, JOB_EXECUTION_MODE: payload.jobExecutionMode, IS_ENABLED: payload.enabled })
        }
        if (path.includes('/jobs/') && req.method() !== 'DELETE') {
          const j = state.data.jobs.find(j => j.JOB_ID === path.split('/').at(-1))
          Object.assign(j, { JOB_NAME: payload.jobName, SQL_COMMAND: payload.sqlCommand, IS_ENABLED: payload.enabled })
        }
        if (req.method() === 'DELETE') {
          const id = path.split('/').at(-1)
          if (path.includes('/workflows/')) {
            state.data.workflows = state.data.workflows.filter(w => w.WORKFLOW_ID !== id)
            state.data.rows = state.data.rows.filter(row => row.workflowId !== id)
          }
          if (path.includes('/jobs/')) state.data.jobs = state.data.jobs.filter(j => j.JOB_ID !== id)
        }
        if (path === `${prefix}/workflows` && req.method() === 'POST') {
          const id = `created-workflow-${state.mutations.length}`
          createdWorkflowId = id
          state.data.workflows.push({ WORKFLOW_ID: id, WORKFLOW_NAME: payload.workflowName,
            WORKFLOW_GROUP: payload.workflowGroup, DESCRIPTION: payload.description, IS_ENABLED: payload.enabled,
            JOB_EXECUTION_MODE: payload.jobExecutionMode, ALLOW_MANUAL_TRIGGER: payload.allowManualTrigger,
            ALLOW_EXTERNAL_TRIGGER: false, IS_SCHEDULE_ENABLED: false })
          state.data.rows.push({ id, workflowId: id, name: payload.workflowName, jobId: null, parentId: null })
          if (payload.entryJobId) state.data.assignments.push({ WORKFLOW_ID: id, JOB_ID: payload.entryJobId,
            JOB_SEQUENCE: 1, PARENT_WORKFLOW_ID: id, PARENT_JOB_ID: null })
        }
        if (path === `${prefix}/jobs` && req.method() === 'POST') {
          const id = `created-job-${state.mutations.length}`
          state.data.jobs.push({ JOB_ID: id, JOB_NAME: payload.jobName, JOB_TYPE: payload.jobType,
            JOB_LAYER: payload.jobLayer, SQL_COMMAND: payload.sqlCommand, DBT_COMMAND: payload.dbtCommand,
            DBT_PROJECT_FQN: payload.dbtProjectFqn, DBT_TARGET: payload.dbtTarget, IS_ENABLED: payload.enabled })
          if (payload.workflowId) {
            const previous = state.data.assignments.filter(a => a.WORKFLOW_ID === payload.workflowId)
            state.data.assignments.push({ WORKFLOW_ID: payload.workflowId, JOB_ID: id, JOB_SEQUENCE: previous.length + 1,
              PARENT_WORKFLOW_ID: previous.length ? null : payload.workflowId, PARENT_JOB_ID: previous.at(-1)?.JOB_ID || null })
          }
        }
        if (path === `${prefix}/job-order`) {
          for (const order of payload.orders) {
            state.data.assignments = state.data.assignments.filter(a => a.WORKFLOW_ID !== order.workflowId)
            state.data.assignments.push(...order.jobIds.map((id, index) => ({ WORKFLOW_ID: order.workflowId, JOB_ID: id,
              JOB_SEQUENCE: index + 1, PARENT_WORKFLOW_ID: index ? null : order.workflowId,
              PARENT_JOB_ID: index ? order.jobIds[index - 1] : null })))
          }
        }
        state.data.revision++
      }
      body = createdWorkflowId ? { ...state.data, workflowId: createdWorkflowId } : state.data
    }
    if (path === '/api/orchestration/configuration') body = { ...configuration(), source: 'Snowflake existing catalog', revision: 'sf-1' }
    if (path === '/api/orchestration/engine') body = { ok: true, installed: true, runsEnabled: true }
    if (path === '/api/orchestration/monitor') body = { ok: true, rows: [], submissions: [] }
    return route.fulfill({ json: body })
  })
  await page.goto(`/?page=${target}`)
  if (!state.fail) {
    if (target === 'orchestrationDependencies') await expect(page.locator('.dependency-canvas')).toBeVisible()
    else await expect(page.getByLabel('Configuration source', { exact: true })).toHaveValue('POSTGRES')
  }
  return state
}

function expectPostgresOnly(state) {
  expect(state.requests.filter(path => path.startsWith('/api/orchestration/') && !path.startsWith(prefix) && path !== '/api/orchestration/task-engine/monitor')).toEqual([])
  expect(state.mutations.every(m => m.payload.revision >= 1)).toBe(true)
  expect(state.errors).toEqual([])
}

test('existing workflow editor saves master settings with revision and survives reload', async ({ page }) => {
  const state = await setup(page)
  await page.getByRole('button', { name: 'Edit workflow WF2', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByLabel('Workflow name', { exact: true }).fill('WF2 revised')
  await dialog.getByLabel('Job execution', { exact: true }).selectOption('PARALLEL')
  await dialog.getByLabel('Workflow enabled', { exact: true }).uncheck()
  await expect(dialog.getByLabel('Schedule enabled')).toBeDisabled()
  await expect(dialog.getByRole('button', { name: 'Delete', exact: true })).toBeVisible()
  await dialog.getByRole('button', { name: 'Save workflow' }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  expect(state.mutations[0].payload).toMatchObject({ revision: 1, workflowName: 'WF2 revised', jobExecutionMode: 'PARALLEL', enabled: false })
  await page.reload()
  await page.getByRole('button', { name: 'Edit workflow WF2 revised', exact: true }).click()
  await expect(page.getByLabel('Job execution', { exact: true })).toHaveValue('PARALLEL')
  await expect(page.getByLabel('Workflow enabled', { exact: true })).not.toBeChecked()
  expectPostgresOnly(state)
})

test('SQL editor saves SQL and disabled state without a per-job timeout or Snowflake command preview', async ({ page }) => {
  const state = await setup(page)
  await page.getByRole('button', { name: 'Show jobs for WF2', exact: true }).click()
  await page.getByRole('button', { name: 'Edit job WF2 SQL', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.getByLabel('Job type', { exact: true })).toBeDisabled()
  await dialog.getByLabel('SQL command', { exact: true }).fill('SELECT 42')
  await expect(dialog.locator('input[type=number]')).toHaveCount(0)
  await dialog.getByLabel('Job enabled', { exact: true }).uncheck()
  await dialog.getByRole('button', { name: 'Save job', exact: true }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  expect(state.mutations[0]).toMatchObject({ path: `${prefix}/jobs/WF2-sql`, payload: { revision: 1, sqlCommand: 'SELECT 42', enabled: false } })
  expect(state.mutations[0].payload).not.toHaveProperty('timeoutSeconds')
  await expect(page.getByRole('button', { name: 'Run workflow WF1', exact: true })).toHaveCount(0)
  expectPostgresOnly(state)
})

test('Workflow is configuration only and does not request execution status', async ({ page }) => {
  const state = await setup(page)
  await page.getByRole('button', { name: 'Expand all', exact: true }).click()
  await expect(page.locator('.wa-page').getByRole('button', { name: /^Run|^Execution history/ })).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Add job to WF2', exact: true })).toBeEnabled()
  expectPostgresOnly(state)
})

test('create a workflow with a reusable entry job, clear filters and persist across reload', async ({ page }) => {
  const state = await setup(page)
  await page.getByLabel('Filter workflow group', { exact: true }).selectOption('DEPENDENCY TEST')
  await page.getByLabel('Search workflows, groups or jobs', { exact: true }).fill('WF1')
  await page.getByRole('button', { name: '+ Workflow', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByLabel('Workflow name', { exact: true }).fill('New workflow')
  await dialog.getByLabel('Workflow group', { exact: true }).selectOption('__new_group__')
  await dialog.getByLabel('New workflow group', { exact: true }).fill('NEW GROUP')
  await dialog.getByLabel('Job execution', { exact: true }).selectOption('PARALLEL')
  await dialog.getByLabel('Entry job', { exact: true }).selectOption('WF1-sql')
  await dialog.getByRole('button', { name: 'Save workflow', exact: true }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Edit workflow New workflow', exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Edit job WF1 SQL', exact: true })).toBeVisible()
  await expect(page.getByLabel('Filter workflow group', { exact: true })).toHaveValue('')
  expect(state.mutations[0]).toMatchObject({ path: `${prefix}/workflows`, payload: {
    revision: 1, workflowName: 'New workflow', workflowGroup: 'NEW GROUP', jobExecutionMode: 'PARALLEL', entryJobId: 'WF1-sql' } })
  await page.reload()
  await page.getByRole('button', { name: 'Edit workflow New workflow', exact: true }).click()
  await expect(page.getByLabel('Job execution', { exact: true })).toHaveValue('PARALLEL')
  await expect(page.getByLabel('Workflow group', { exact: true })).toHaveValue('NEW GROUP')
  expect(state.data.assignments.filter(a => a.WORKFLOW_ID === 'WF1').map(a => a.JOB_ID)).toEqual(['WF1-sql'])
  expectPostgresOnly(state)
})

test('create an empty workflow then assign its first job without starting execution', async ({ page }) => {
  const state = await setup(page)
  await page.getByRole('button', { name: '+ Workflow', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByLabel('Workflow name', { exact: true }).fill('Empty workflow')
  state.conflict = true
  await dialog.getByRole('button', { name: 'Save workflow', exact: true }).click()
  await expect(dialog).toContainText('Configuration changed in another editor')
  await expect(dialog.getByLabel('Workflow name', { exact: true })).toHaveValue('Empty workflow')
  expect(state.data.workflows).toHaveLength(4)
  state.conflict = false
  await dialog.getByRole('button', { name: 'Save workflow', exact: true }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.getByRole('button', { name: '+ Add first job', exact: true })).toBeVisible()
  await page.getByRole('button', { name: '+ Add first job', exact: true }).click()
  await page.getByLabel('Existing job', { exact: true }).selectOption('WF2-sql')
  await page.getByRole('button', { name: 'Add to workflow', exact: true }).click()
  await page.getByRole('button', { name: 'Save changes', exact: true }).click()
  expect(state.mutations.at(-1)).toMatchObject({ path: `${prefix}/job-order`, payload: {
    revision: 2, orders: [{ workflowId: 'created-workflow-2', jobIds: ['WF2-sql'] }] } })
  await expect(page.getByRole('button', { name: 'Edit job WF2 SQL', exact: true })).toBeVisible()
  expectPostgresOnly(state)
})

test('assigning an existing job saves its new order and leaves the original workflow intact', async ({ page }) => {
  const state = await setup(page)
  await page.getByRole('button', { name: 'Add job to WF2', exact: true }).click()
  await page.getByLabel('Existing job', { exact: true }).selectOption('WF1-sql')
  await page.getByRole('button', { name: 'Add to workflow', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Edit job WF1 SQL', exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'Save changes', exact: true }).click()
  expect(state.mutations[0]).toMatchObject({ path: `${prefix}/job-order`, payload: {
    revision: 1, orders: [{ workflowId: 'WF2', jobIds: ['WF2-sql', 'WF1-sql'] }] } })
  await page.reload()
  await page.getByRole('button', { name: 'Show jobs for WF2', exact: true }).click()
  await expect(page.locator('#wa-jobs-WF2').getByRole('row')).toHaveCount(2)
  expect(state.data.assignments.filter(a => a.WORKFLOW_ID === 'WF1').map(a => a.JOB_ID)).toEqual(['WF1-sql'])
  expectPostgresOnly(state)
})

test('create SQL from a workflow persists and appends without a timeout setting', async ({ page }) => {
  const state = await setup(page)
  await page.getByRole('button', { name: 'Add job to WF2', exact: true }).click()
  await page.getByRole('button', { name: '+ Create new job', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByLabel('Job name', { exact: true }).fill('New SQL')
  await dialog.getByLabel('SQL command', { exact: true }).fill('SELECT 42')
  await expect(dialog.locator('input[type=number]')).toHaveCount(0)
  await dialog.getByRole('button', { name: 'Save job', exact: true }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.getByRole('button', { name: 'Edit job New SQL', exact: true })).toBeVisible()
  expect(state.mutations[0]).toMatchObject({ path: `${prefix}/jobs`, payload: {
    revision: 1, workflowId: 'WF2', jobName: 'New SQL', jobType: 'SQL', sqlCommand: 'SELECT 42' } })
  expect(state.mutations[0].payload).not.toHaveProperty('timeoutSeconds')
  await page.reload()
  await page.getByRole('button', { name: 'Show jobs for WF2', exact: true }).click()
  await expect(page.getByRole('button', { name: 'Edit job New SQL', exact: true })).toBeVisible()
  expectPostgresOnly(state)
})

test('create DBT from a workflow permits type selection and uses the PostgreSQL API', async ({ page }) => {
  const state = await setup(page)
  await page.getByRole('button', { name: 'Add job to WF3', exact: true }).click()
  await page.getByRole('button', { name: '+ Create new job', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByLabel('Job name', { exact: true }).fill('New DBT')
  await dialog.getByLabel('Job type', { exact: true }).selectOption('DBT')
  await dialog.locator('.form-field').filter({ hasText: 'DBT command' }).locator('textarea').fill('dbt build --select example')
  await dialog.getByRole('button', { name: 'Save job', exact: true }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  expect(state.mutations[0]).toMatchObject({ path: `${prefix}/jobs`, payload: {
    workflowId: 'WF3', jobType: 'DBT', dbtCommand: 'dbt build --select example',
    dbtProjectFqn: '[DATABASE].[DBT_SCHEMA].[DBT_PROJECT]', dbtTarget: '[DBT_TARGET]' } })
  expectPostgresOnly(state)
})

test('top-level Job creates an unassigned job and a conflict retains the form', async ({ page }) => {
  const state = await setup(page)
  await page.locator('.page-header-actions').getByRole('button', { name: '+ Job', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByLabel('Job name', { exact: true }).fill('Reusable SQL')
  await dialog.getByLabel('SQL command', { exact: true }).fill('SELECT 99')
  state.conflict = true
  await dialog.getByRole('button', { name: 'Save job', exact: true }).click()
  await expect(dialog).toContainText('Configuration changed in another editor')
  await expect(dialog.getByLabel('SQL command', { exact: true })).toHaveValue('SELECT 99')
  expect(state.mutations[0].payload).not.toHaveProperty('workflowId')
  expect(state.data.jobs).toHaveLength(4)
  state.conflict = false
  await dialog.getByRole('button', { name: 'Save job', exact: true }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  expect(state.data.jobs).toHaveLength(5)
  expect(state.data.assignments).toHaveLength(4)
  expectPostgresOnly(state)
})

test('dependency editor preserves jobs and independently saves parent freshness and outcome rules', async ({ page }) => {
  const state = await setup(page, 'orchestrationDependencies')
  const assignments = structuredClone(state.data.rows.filter(row => row.jobId))
  await page.locator('.react-flow__edge[data-id="WF4"]').focus()
  await page.keyboard.press('Enter')
  await page.getByRole('dialog').getByRole('checkbox').uncheck()
  await page.getByRole('dialog').getByRole('button', { name: 'Apply rules', exact: true }).click()
  await page.locator('.react-flow__edge[data-id="WF2"]').focus()
  await page.keyboard.press('Enter')
  await page.getByRole('dialog').getByLabel('WF2 condition', { exact: true }).selectOption('OnErrorOrWarning')
  await expect(page.getByRole('dialog').getByLabel('SQL condition', { exact: true })).toBeDisabled()
  await page.getByRole('dialog').getByRole('button', { name: 'Apply rules', exact: true }).click()
  await expect(page.locator('.dependency-save-status')).toHaveText('Live · All changes saved')
  const payload = state.mutations[0].payload
  expect(payload.rows.find(row => row.id === 'WF4').parentMustBeNewer).toBe(false)
  expect(payload.rows.find(row => row.id === 'WF2')).toMatchObject({ success: false, warning: true, error: true })
  expect(payload.rows.filter(row => row.jobId)).toEqual(assignments)
  expectPostgresOnly(state)
})

test('revision conflicts retain the draft and require refresh before resaving', async ({ page }) => {
  const state = await setup(page)
  await page.getByRole('button', { name: 'Edit workflow WF2', exact: true }).click()
  await page.getByLabel('Workflow name', { exact: true }).fill('My draft')
  state.conflict = true
  await page.getByRole('button', { name: 'Save workflow', exact: true }).click()
  await expect(page.getByRole('dialog')).toContainText('Configuration changed in another editor')
  await expect(page.getByLabel('Workflow name', { exact: true })).toHaveValue('My draft')
  await expect(page.getByLabel('Configuration source', { exact: true })).toBeDisabled()
  await page.getByRole('button', { name: 'Cancel', exact: true }).click()
  state.data.revision = 2; state.conflict = false
  await page.getByRole('button', { name: 'Refresh', exact: false }).click()
  await page.getByRole('button', { name: 'Edit workflow WF2', exact: true }).click()
  await page.getByRole('button', { name: 'Save workflow', exact: true }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  expect(state.mutations.at(-1).payload.revision).toBe(2)
  expectPostgresOnly(state)
})

test('PostgreSQL failure keeps the selected store and never falls back to Snowflake', async ({ page }) => {
  const state = await setup(page, 'orchestrationDependencies')
  state.fail = true
  await expect(page.getByRole('alert')).toContainText('Prototype database unavailable')
  await expect(page.locator('.dependency-canvas')).toBeVisible()
  expectPostgresOnly(state)
})

test('hidden source selector retains stored routing across reload', async ({ page }) => {
  const state = await setup(page, 'orchestrationDependencies')
  await expect(page.getByLabel('Configuration source', { exact: true })).toBeHidden()
  await page.evaluate(() => window.sessionStorage.setItem('kumoConfigurationSource', 'SNOWFLAKE'))
  await page.reload()
  await expect(page.locator('.dependency-canvas')).toBeVisible()
  expect(state.requests).toContain('/api/orchestration/configuration')
  expect(state.mutations).toEqual([])
  expect(state.errors).toEqual([])
})

test('existing Job page uses the same PostgreSQL master and revision', async ({ page }) => {
  const state = await setup(page)
  await page.getByRole('navigation', { name: 'Main navigation' }).getByRole('button', { name: 'Jobs', exact: true }).click()
  await expect(page.getByRole('heading', { name: 'Jobs', exact: true })).toBeVisible()
  await expect(page.getByRole('row').filter({ hasText: 'WF2 SQL' })).toContainText('WF2')
  await page.getByRole('row').filter({ hasText: 'WF2 SQL' }).getByRole('button', { name: 'Edit', exact: true }).click()
  await page.getByLabel('Job name', { exact: true }).fill('Updated SQL')
  await page.getByRole('button', { name: 'Save job', exact: true }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  expect(state.mutations[0]).toMatchObject({ path: `${prefix}/jobs/WF2-sql`, payload: { revision: 1, jobName: 'Updated SQL' } })
  expectPostgresOnly(state)
})


test('removing jobs and workflow links enables confirmed revision guarded workflow deletion', async ({ page }) => {
  const state = await setup(page)
  await page.getByRole('button', { name: 'Edit workflow WF1', exact: true }).click()
  await page.getByRole('dialog').getByRole('button', { name: 'Delete', exact: true }).click()
  await expect(page.getByRole('dialog')).toContainText('Remove every job and save')
  expect(state.mutations).toEqual([])
  await page.getByRole('dialog').getByRole('button', { name: 'Cancel', exact: true }).click()
  await page.getByRole('button', { name: 'Show jobs for WF1', exact: true }).click()
  await page.getByRole('button', { name: 'Remove WF1 SQL from WF1', exact: true }).click()
  await page.getByRole('button', { name: 'Save changes', exact: true }).click()
  expect(state.mutations[0]).toMatchObject({ path: `${prefix}/job-order`, payload: { revision: 1, orders: [{ workflowId: 'WF1', jobIds: [] }] } })
  await page.getByRole('button', { name: 'Edit workflow WF1', exact: true }).click()
  await page.getByRole('dialog').getByRole('button', { name: 'Delete', exact: true }).click()
  await expect(page.getByRole('dialog')).toContainText('Remove every parent and child')
  expect(state.mutations).toHaveLength(1)
  await page.getByRole('dialog').getByRole('button', { name: 'Cancel', exact: true }).click()
  // The dependency editor removes these links; reload its resulting catalog.
  state.data.rows = state.data.rows.map(row => !row.jobId ? { ...row, parentId: null } : row)
  await page.reload()
  await page.getByRole('button', { name: 'Edit workflow WF1', exact: true }).click()
  await page.getByRole('dialog').getByRole('button', { name: 'Delete', exact: true }).click()
  expect(state.mutations).toHaveLength(1)
  await page.getByRole('dialog').getByRole('button', { name: 'Confirm delete', exact: true }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  expect(state.mutations[1]).toMatchObject({ method: 'DELETE', path: `${prefix}/workflows/WF1`, payload: { revision: 2 } })
  await expect(page.getByRole('button', { name: 'Edit workflow WF1', exact: true })).toHaveCount(0)
  expectPostgresOnly(state)
})

test('job deletion requires unassignment and retains revision on server conflict', async ({ page }) => {
  const state = await setup(page)
  await page.getByRole('button', { name: 'Show jobs for WF2', exact: true }).click()
  await page.getByRole('button', { name: 'Edit job WF2 SQL', exact: true }).click()
  await page.getByRole('dialog').getByRole('button', { name: 'Delete', exact: true }).click()
  await expect(page.getByRole('dialog')).toContainText('Remove')
  expect(state.mutations).toHaveLength(0)
  await page.getByRole('dialog').getByRole('button', { name: 'Cancel', exact: true }).click()
  await page.getByRole('button', { name: 'Remove WF2 SQL from WF2', exact: true }).click()
  await expect(page.locator('.page-header-actions').getByRole('button', { name: 'Jobs', exact: true })).toBeDisabled()
  await page.getByRole('button', { name: 'Save changes', exact: true }).click()
  await page.locator('.page-header-actions').getByRole('button', { name: 'Jobs', exact: true }).click()
  await page.getByLabel('Filter job assignments', { exact: true }).selectOption('unassigned')
  await expect(page.getByRole('row').filter({ hasText: 'WF2 SQL' })).toContainText('Unassigned')
  await page.getByRole('row').filter({ hasText: 'WF2 SQL' }).getByRole('button', { name: 'Edit', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('button', { name: 'Delete', exact: true }).click()
  expect(state.mutations).toHaveLength(1)
  state.conflict = true
  await dialog.getByRole('button', { name: 'Confirm delete', exact: true }).click()
  await expect(dialog).toContainText('Configuration changed in another editor')
  expect(state.mutations[1]).toMatchObject({ method: 'DELETE', path: `${prefix}/jobs/WF2-sql`, payload: { revision: 2 } })
  state.conflict = false
  await dialog.getByRole('button', { name: 'Confirm delete', exact: true }).click()
  await expect(page.getByRole('dialog')).toHaveCount(0)
  await expect(page.getByRole('row').filter({ hasText: 'WF2 SQL' })).toHaveCount(0)
  await expect(page.getByText('No jobs match the current filters.', { exact: true })).toBeVisible()
  await page.reload()
  await expect(page.getByRole('row').filter({ hasText: 'WF2 SQL' })).toHaveCount(0)
  expectPostgresOnly(state)
})

test('Jobs lists newly created unassigned jobs and searches their workflow usage', async ({ page }) => {
  const state = await setup(page)
  await page.getByRole('navigation').getByRole('button', { name: 'Jobs', exact: true }).click()
  await page.locator('.page-header-actions').getByRole('button', { name: '+ Job', exact: true }).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByLabel('Job name', { exact: true }).fill('Reusable unassigned SQL')
  await dialog.getByLabel('Job layer', { exact: true }).selectOption('RAW')
  await dialog.getByLabel('SQL command', { exact: true }).fill('SELECT 99')
  await dialog.getByRole('button', { name: 'Save job', exact: true }).click()
  await expect(dialog).toHaveCount(0)
  expect(state.mutations[0]).toMatchObject({ method: 'POST', path: `${prefix}/jobs`, payload: { revision: 1, jobName: 'Reusable unassigned SQL' } })
  expect(state.mutations[0].payload).not.toHaveProperty('workflowId')
  const orphan = page.getByRole('row').filter({ hasText: 'Reusable unassigned SQL' })
  await expect(orphan).toBeVisible()
  await expect(orphan).toContainText('Unassigned')
  await page.getByLabel('Filter job assignments', { exact: true }).selectOption('unassigned')
  await expect(page.locator('.orchestration-job-table tbody tr')).toHaveCount(1)
  await page.getByLabel('Search jobs', { exact: true }).fill('not found')
  await expect(page.getByText('No jobs match the current filters.', { exact: true })).toBeVisible()
  await page.getByLabel('Search jobs', { exact: true }).fill('reusable')
  await expect(orphan).toBeVisible()
  await page.getByLabel('Filter job assignments', { exact: true }).selectOption('assigned')
  await expect(orphan).toHaveCount(0)
  state.data.workflows.find(w => w.WORKFLOW_ID === 'WF2').WORKFLOW_NAME = 'Connected workflow'
  state.data.assignments.push({ WORKFLOW_ID: 'WF2', JOB_ID: 'WF1-sql', JOB_SEQUENCE: 2, PARENT_JOB_ID: 'WF2-sql' })
  await page.getByRole('button', { name: /Refresh/ }).click()
  await page.getByLabel('Search jobs', { exact: true }).fill('connected workflow')
  await expect(page.locator('.orchestration-job-table tbody tr')).toHaveCount(2)
  const shared = page.getByRole('row').filter({ hasText: 'WF1 SQL' })
  await expect(shared).toContainText('WF1, Connected workflow')
  await shared.getByRole('button', { name: 'Edit', exact: true }).click()
  await dialog.getByRole('button', { name: 'Delete', exact: true }).click()
  await expect(dialog).toContainText('used by 2 workflows')
  expect(state.mutations).toHaveLength(1)
  expectPostgresOnly(state)
})

test('workflow column sorting preserves draft execution order and sends only intentional edits', async ({ page }) => {
  const state = await setup(page)
  state.data.workflows.reverse()
  state.data.workflows.find(w => w.WORKFLOW_ID === 'WF2').IS_ENABLED = false
  state.data.assignments.push({ WORKFLOW_ID: 'WF1', JOB_ID: 'WF2-sql', JOB_SEQUENCE: 2, PARENT_JOB_ID: 'WF1-sql' })
  await page.getByRole('button', { name: /Refresh/ }).click()
  const names = page.locator('.wa-table .om-parent th strong')
  await expect(names).toHaveText(['WF1', 'WF2', 'WF3', 'WF4'])
  await page.getByRole('button', { name: 'Sort by Workflow / Job', exact: true }).click()
  await expect(names).toHaveText(['WF4', 'WF3', 'WF2', 'WF1'])
  await page.getByRole('button', { name: 'Sort by State', exact: true }).click()
  await expect(names).toHaveText(['WF2', 'WF1', 'WF3', 'WF4'])
  expect(state.mutations).toEqual([])
  await page.getByRole('button', { name: 'Show jobs for WF1', exact: true }).click()
  const jobs = page.locator('#wa-jobs-WF1 .om-job-name strong')
  await expect(jobs).toHaveText(['WF1 SQL', 'WF2 SQL'])
  await page.getByRole('button', { name: 'Move WF2 SQL up in WF1', exact: true }).click()
  await expect(jobs).toHaveText(['WF2 SQL', 'WF1 SQL'])
  await page.getByRole('button', { name: 'Sort by Workflow / Job', exact: true }).click()
  await expect(names).toHaveText(['WF1', 'WF2', 'WF3', 'WF4'])
  await expect(jobs).toHaveText(['WF2 SQL', 'WF1 SQL'])
  await page.getByRole('button', { name: 'Save changes', exact: true }).click()
  expect(state.mutations[0]).toMatchObject({ path: `${prefix}/job-order`, payload: {
    revision: 1, orders: [{ workflowId: 'WF1', jobIds: ['WF2-sql', 'WF1-sql'] }] } })
  expectPostgresOnly(state)
})
