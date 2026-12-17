import { test, expect } from '@playwright/test'

const prefix = '/api/orchestration/task-engine/plans'
const first = '11111111-1111-4111-8111-111111111111'
const second = '22222222-2222-4222-8222-222222222222'
const stamp = '2026-11-30T10:00:00Z'
const rule = { key: 'a', name: 'WF1', inPlan: true, allow: true, success: true, warning: false, error: false, parentMustBeNewer: true }
const node = (key, name, status, parents = []) => ({ key, name, status, parents, issues: [], mode: 'SEQUENTIAL', message: '',
  jobs: [{ key: key + '-job', name: name + ' SQL', type: 'SQL', layer: 'GENERAL', status }] })

async function setup(page) {
  await page.clock.install({ time: new Date(stamp) })
  await page.addInitScript(() => {
    window.__testVisibility = 'visible'
    Object.defineProperty(document, 'visibilityState', { get: () => window.__testVisibility })
    window.__streams = []
    window.EventSource = class { constructor(url) { window.__streams.push(url) } addEventListener() {} close() {} }
  })
  const live = { id: first, name: 'WF1 saved', status: 'RUNNING', active: true, rootKey: 'a', configurationRevision: 7,
    requestedAt: stamp, requestedBy: 'Tester', trigger: 'MANUAL', workflowCount: 3, omitted: [],
    manualEntryParentsBypassed: true, nodes: [node('a', 'WF1', 'SUCCESS'), node('b', 'WF2', 'BLOCKED', [rule]), node('c', 'WF3', 'RUNNING', [rule])] }
  const old = { ...live, id: second, name: 'Historic plan', status: 'SUCCESS', active: false, configurationRevision: 6,
    requestedAt: '2026-11-29T10:00:00Z', endedAt: stamp, nodes: [node('a', 'Original workflow name', 'SUCCESS')] }
  const state = { plans: [live, old], requests: [], errors: [], writes: [], fail: false, gates: {} }
  const decisions = [
    { id: '103', decidedAt: stamp, workflowKey: 'b', workflowName: 'WF2', decision: 'NODE_BLOCKED', component: 'dependency', actor: 'Worker', evaluationId: 'evaluation-1',
      facts: { state: 'BLOCKED', blockers: [{ parent: 'a', reason: 'Parent completed before the child last started' }],
        parentChecks: [{ parent: 'a', state: 'SUCCESS', decision: 'STALE_PARENT', rule, endedAt: '2026-11-30T08:00:00Z', childLastStartedAt: '2026-11-30T09:00:00Z' }],
        relatedChecks: [{ nodeKey: 'c', cascadeId: second, state: 'RUNNING', decision: 'WAIT_FOR_RELATED_EXECUTION' }] } },
    { id: '102', decidedAt: stamp, workflowKey: 'c', workflowName: 'WF3', decision: 'NODE_ADMITTED', component: 'dependency', facts: { state: 'ADMITTED' } },
    { id: '101', decidedAt: stamp, workflowKey: null, workflowName: null, decision: 'REQUEST_ACCEPTED', component: 'admission', facts: { selectedKeys: ['a', 'b', 'c'], manualEntryParentsBypassed: true } }
  ]
  page.on('pageerror', error => state.errors.push(error.message))
  await page.route('**/api/**', async route => {
    const req = route.request(), url = new URL(req.url()), path = url.pathname
    state.requests.push(path + url.search)
    if (req.method() !== 'GET') state.writes.push(path)
    let body = { ok: true }
    if (path === '/api/health') body = { ok: true, environment: 'DEV', taskPrototypeEnabled: true, postgresEnginePrimary: true, legacyEngineRetired: true }
    if (path === '/api/session') body = { ok: true, userName: 'TESTER', displayName: 'Tester' }
    if (path === '/api/orchestration/task-engine/monitor') body = { ok: true, source: 'POSTGRES', rows: [], generatedAt: stamp, submissions: [], warnings: [], refreshSeconds: 5 }
    if (path === '/api/orchestration/task-engine/history') body = { ok: true, source: 'POSTGRES', generatedAt: stamp, nextCursor: null,
      runs: state.plans.map((plan, index) => ({ runId: 'workflow-run-' + index, cascadeId: plan.id, workflowId: 'wf-' + index,
        workflowName: plan.name, workflowGroup: 'DEV', status: plan.status, requestedAt: plan.requestedAt,
        start: stamp, end: plan.endedAt, requestedBy: 'Tester', mode: 'WORKFLOW', triggerSource: 'MANUAL', jobs: [],recoveryPlan:plan.recoveryPlan })) }
    if (path === prefix) {
      const status = url.searchParams.get('status'), search = url.searchParams.get('search')
      body = { ok: true, plans: state.plans.filter(p => (!status || status === 'ACTIVE' && p.active || p.status === status) && (!search || p.name.includes(search))), nextCursor: null }
    }
    if (path.startsWith(prefix + '/')) {
      if (state.fail) return route.fulfill({ status: 503, json: { error: 'Decision database unavailable' } })
      const identity = path.split('/')[5]
      if (state.gates[identity]) await state.gates[identity]
      if (path.endsWith('/decisions')) {
        if (identity === second) return route.fulfill({ json: { ok: true, decisions: [{ ...decisions[2], id: '80', facts: { reason: 'HISTORIC_PLAN_ONLY' }, decision: 'NODE_STATE_CHANGED' }], nextCursor: null } })
        const workflow = url.searchParams.get('workflowKey')
        body = { ok: true, decisions: url.searchParams.get('before') ? [{ ...decisions[2], id: '99', decision: 'DISPATCH_RETRY_REQUESTED', facts: { reason: 'OLDER_REASON' } }]
          : decisions.filter(d => !workflow || !d.workflowKey || d.workflowKey === workflow), nextCursor: url.searchParams.get('before') ? null : '101' }
      } else body = { ok: true, plan: state.plans.find(p => p.id === identity) }
    }
    return route.fulfill({ json: body })
  })
  await page.goto('/?page=orchestrationHistory')
  await expect(page.getByRole('heading', { name: 'Execution History', exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Plan 11111111', exact: true })).toBeVisible()
  return state
}

function noSnowflake(state) {
  expect(state.requests.filter(path => path.startsWith('/api/orchestration/') && !path.startsWith('/api/orchestration/task-engine/'))).toEqual([])
  expect(state.requests.filter(path => path.startsWith('/api/snowflake/ping'))).toEqual([])
  expect(state.writes).toEqual([])
  expect(state.errors).toEqual([])
}

test('accepted plan and recorded parent comparisons are visible without re-planning or Snowflake', async ({ page }) => {
  const state = await setup(page)
  await page.getByRole('button', { name: 'Plan 11111111', exact: true }).click()
  await expect(page.locator('.dm-plan-header')).toContainText('Configuration revision 7')
  await expect(page.locator('.dm-notice')).toContainText('Manual entry')
  await page.getByRole('tab', { name: 'Execution plan', exact: true }).click()
  const tree = page.getByRole('region', { name: 'Execution plan' })
  await expect(tree.locator('.run-plan-node > summary').filter({ hasText: 'WF2' })).toContainText('BLOCKED')
  await expect(tree.locator('.run-plan-node > summary').filter({ hasText: 'WF3' })).toContainText('RUNNING')
  await page.getByRole('tab', { name: 'Decision history', exact: true }).click()
  const decision = page.locator('.dm-decision-table > tbody > tr').filter({ hasText: 'Node blocked' })
  await decision.locator('.dm-decision-details > summary').click()
  await expect(decision).toContainText('09:00:00')
  await expect(decision).toContainText('10:00:00')
  await expect(decision).toContainText('Too old · fails')
  await expect(decision).toContainText('Parent finished > workflow previous start')
  await expect(decision.getByLabel('Overlap checks')).toContainText('Plan 22222222 · RUNNING')
  await expect(page).toHaveURL(/page=orchestrationHistory$/)
  expect(state.requests.filter(path => path.includes('/graphs/') || path.includes('/configuration'))).toEqual([])
  noSnowflake(state)
})

test('workflow filter includes plan events and older decision pages stay stable', async ({ page }) => {
  const state = await setup(page)
  await page.getByRole('button', { name: 'Plan 11111111', exact: true }).click()
  await page.getByLabel('Filter decisions by workflow').selectOption('b')
  const table = page.locator('.dm-decision-table')
  await expect(table).toContainText('Node blocked')
  await expect(table).toContainText('Request accepted')
  await expect(table).not.toContainText('Node admitted')
  await page.getByRole('button', { name: 'Older decisions', exact: true }).click()
  await expect(table).toContainText('Older reason')
  const before = state.requests.filter(path => path.includes('/decisions?')).length
  await page.clock.runFor(8000)
  expect(state.requests.filter(path => path.includes('/decisions?'))).toHaveLength(before)
  await page.getByRole('button', { name: 'Latest decisions', exact: true }).click()
  await expect(table).toContainText('Node blocked')
  noSnowflake(state)
})

test('History opens the exact failed execution recovery preview and cancellation preserves history', async ({ page }) => {
  const state=await setup(page)
  state.plans[0].status='FAILED';state.plans[0].recoveryPlan={cascadeId:first,nodeId:'failed-node'}
  const preview={ok:true,rootKey:'a',configurationRevision:7,previewToken:'a'.repeat(64),omitted:[],
    recovery:{retainedCount:1,executeCount:1,changedCommands:[]},nodes:[{...node('a','WF1 saved','FAILED'),jobs:[
      {key:'one',name:'Previously successful SQL',type:'SQL',layer:'GENERAL',action:'RETAIN'},
      {key:'two',name:'Failed SQL',type:'SQL',layer:'GENERAL',action:'EXECUTE'}]}]}
  let previews=0
  await page.route('**/cascades/*/nodes/*/recovery-plan',async route=>{
    expect(new URL(route.request().url()).pathname).toBe(`/api/orchestration/task-engine/cascades/${first}/nodes/failed-node/recovery-plan`)
    previews++;await route.fulfill({json:preview})
  })
  await page.getByRole('button',{name:'↻ Refresh',exact:true}).click()
  await page.getByRole('button',{name:'Recover execution plan for run workflow-run-0',exact:true}).click()
  await expect(page.getByRole('heading',{name:'Recover execution plan',exact:true})).toBeVisible()
  await expect(page.getByText('Retain previous success',{exact:true})).toBeVisible()
  await page.getByRole('button',{name:'Cancel',exact:true}).click()
  expect(previews).toBeGreaterThan(0)
  await expect(page.getByRole('heading',{name:'Execution History',exact:true})).toBeVisible()
  noSnowflake(state)
})

test('saved recovery plan labels retained jobs as original successes',async({page})=>{
  const state=await setup(page)
  state.plans[0].jobRecovery={retainedCount:1,executeCount:1}
  state.plans[0].nodes[0].jobs[0].action='RETAIN'
  state.plans[0].nodes[0].jobs[0].retainedFrom={nodeId:'original-run',attemptId:'original-attempt'}
  await page.getByRole('button',{name:'Plan 11111111',exact:true}).click()
  await expect(page.getByText('Job recovery: 1 successful jobs retained',{exact:false})).toBeVisible()
  await page.getByRole('tab',{name:'Execution plan',exact:true}).click()
  await page.locator('.run-plan-entry > summary').click()
  await page.locator('.run-plan-entry .run-plan-jobs > summary').click()
  await expect(page.getByText('Retain previous success',{exact:true})).toBeVisible()
  noSnowflake(state)
})

test('active plans update live and finished plan details stop polling', async ({ page }) => {
  const state = await setup(page)
  await page.getByRole('button', { name: 'Plan 11111111', exact: true }).click()
  await page.getByRole('tab', { name: 'Execution plan', exact: true }).click()
  const tree = page.getByRole('region', { name: 'Execution plan' })
  await expect(tree.locator('.run-plan-node > summary').filter({ hasText: 'WF3' })).toContainText('RUNNING')
  state.plans[0].nodes[2].status = 'SUCCESS'; state.plans[0].status = 'FAILED'; state.plans[0].active = false
  await page.clock.runFor(2100)
  await expect(tree.locator('.run-plan-node > summary').filter({ hasText: 'WF3' })).toContainText('SUCCESS')
  await expect(page.locator('.dm-live-label')).toHaveText('Saved execution')
  const details = state.requests.filter(path => path === prefix + '/' + first).length
  const decisions = state.requests.filter(path => path.startsWith(prefix + '/' + first + '/decisions')).length
  await page.clock.runFor(6500)
  expect(state.requests.filter(path => path === prefix + '/' + first)).toHaveLength(details)
  expect(state.requests.filter(path => path.startsWith(prefix + '/' + first + '/decisions'))).toHaveLength(decisions)
  noSnowflake(state)
})

test('late responses cannot replace another selected plan and errors retain the saved view', async ({ page }) => {
  const state = await setup(page)
  let release
  state.gates[first] = new Promise(resolve => { release = resolve })
  await page.getByRole('button', { name: 'Plan 11111111', exact: true }).click()
  await expect.poll(() => state.requests.includes(prefix + '/' + first)).toBe(true)
  await page.getByRole('button', { name: 'Close execution plan', exact: true }).click()
  await page.getByRole('button', { name: 'Plan 22222222', exact: true }).click()
  await expect(page.locator('.dm-plan-header')).toContainText('Historic plan')
  release()
  await page.clock.runFor(2100)
  await expect(page.locator('.dm-plan-header')).not.toContainText('WF1 saved')
  await expect(page.locator('.dm-decision-table')).toContainText('Historic plan only')
  await expect(page.locator('.dm-decision-table')).not.toContainText('Node blocked')
  await page.getByRole('tab', { name: 'Execution plan', exact: true }).click()
  await expect(page.getByRole('region', { name: 'Execution plan' })).toContainText('Original workflow name')
  state.fail = true
  await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
  await expect(page.getByRole('alert').first()).toContainText('Decision database unavailable')
  await expect(page.getByRole('region', { name: 'Execution plan' })).toContainText('Original workflow name')
  noSnowflake(state)
})

test('hidden tabs stop plan and decision polling and resume on return', async ({ page }) => {
  const state = await setup(page)
  await page.getByRole('button', { name: 'Plan 11111111', exact: true }).click()
  await expect(page.locator('.dm-decision-table')).toContainText('Node blocked')
  await page.evaluate(() => { window.__testVisibility = 'hidden'; document.dispatchEvent(new Event('visibilitychange')) })
  const before = state.requests.filter(path => path.startsWith(prefix)).length
  await page.clock.runFor(12000)
  expect(state.requests.filter(path => path.startsWith(prefix))).toHaveLength(before)
  await page.evaluate(() => { window.__testVisibility = 'visible'; document.dispatchEvent(new Event('visibilitychange')) })
  await expect.poll(() => state.requests.filter(path => path.startsWith(prefix)).length).toBeGreaterThan(before)
  noSnowflake(state)
})


test('closing the modal preserves History filters and stops its plan reads', async ({ page }) => {
  const state = await setup(page)
  await page.getByLabel('Search execution history').fill('WF1')
  await page.getByRole('button', { name: 'Search', exact: true }).click()
  await page.getByRole('button', { name: 'Expand all', exact: true }).click()
  const opener = page.getByRole('button', { name: 'Plan 11111111', exact: true })
  await opener.click()
  const dialog = page.getByRole('dialog', { name: 'Execution plan details' })
  await expect(dialog.getByRole('tab', { name: 'Decision history', exact: true })).toHaveAttribute('aria-selected', 'true')
  await expect(dialog.locator('.dm-decision-table')).toContainText('Node blocked')
  await dialog.getByRole('tab', { name: 'Execution plan', exact: true }).click()
  const lastSummary = dialog.locator('.run-plan-node > summary').last()
  await lastSummary.focus()
  await page.keyboard.press('Tab')
  await expect(dialog.getByLabel('Live', { exact: true })).toBeFocused()
  await page.keyboard.press('Shift+Tab')
  await expect(lastSummary).toBeFocused()
  await page.keyboard.press('Escape')
  await expect(dialog).toHaveCount(0)
  await expect(opener).toBeFocused()
  await expect(page.getByLabel('Search execution history')).toHaveValue('WF1')
  await expect(page.getByRole('button', { name: 'Hide jobs for run workflow-run-0', exact: true })).toBeVisible()
  const before = state.requests.filter(path => path.startsWith(prefix)).length
  await page.clock.runFor(8000)
  expect(state.requests.filter(path => path.startsWith(prefix))).toHaveLength(before)
  await opener.click()
  await expect(dialog).toBeVisible()
  await dialog.getByRole('button', { name: 'Close execution plan', exact: true }).click()
  await expect(dialog).toHaveCount(0)
  expect(state.requests.filter(path => path === prefix || path.startsWith(prefix + '?'))).toEqual([])
  noSnowflake(state)
})
