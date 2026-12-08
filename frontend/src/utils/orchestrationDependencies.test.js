import test from 'node:test'
import assert from 'node:assert/strict'
import { addWorkflowParent, createRunPreview, dependencyCondition, dependencyConditions, dependencyRequestRows, evaluateDependency, removeWorkflowParent, sampleConfiguration, validateConfiguration, workflowParentIssue } from './orchestrationDependencies.js'

const fresh = () => structuredClone(sampleConfiguration)

test('save requests send current named conditions, preserving custom flags and job assignments', () => {
  const rows = fresh()
  const child = rows.find(row => row.id === 'wf2')
  child.condition = 'OnSuccess'
  Object.assign(child, { success: false, warning: true, error: true })
  const request = dependencyRequestRows(rows)
  assert.equal(request.find(row => row.id === 'wf2').condition, 'OnErrorOrWarning')
  assert.equal(child.condition, 'OnSuccess')
  assert.deepEqual(request.filter(row => row.jobId), rows.filter(row => row.jobId))
  Object.assign(child, { success: true, warning: false, error: true })
  assert.equal(dependencyRequestRows(rows).find(row => row.id === 'wf2').condition, null)
})

test('named conditions release only their accepted parent outcomes and still wait for completion and freshness', () => {
  const outcomes = {
    OnSuccess: ['SUCCESS'], OnSuccessOrWarning: ['SUCCESS', 'WARNING'],
    OnError: ['ERROR'], OnErrorOrWarning: ['ERROR', 'WARNING'], Unconditional: ['SUCCESS', 'WARNING', 'ERROR']
  }
  for (const condition of dependencyConditions) {
    const rows = fresh(), target = rows.find(row => row.id === 'wf2')
    Object.assign(target, condition.rules, { parentMustBeNewer: true })
    const runs = createRunPreview(rows, 'fresh')
    for (const status of ['SUCCESS', 'WARNING', 'ERROR', 'SKIPPED', 'RUNNING', 'WAITING']) {
      runs.wf1.status = status
      const expected = outcomes[condition.value].includes(status) ? 'READY' : ['RUNNING', 'WAITING'].includes(status) ? 'WAITING' : 'BLOCKED'
      assert.equal(evaluateDependency(target, rows, runs).state, expected, `${condition.value} / ${status}`)
    }
    runs.wf1.status = outcomes[condition.value][0]
    runs.wf1.endedAt = '2026-12-08T09:00:00'
    runs.wf2.lastStartedAt = '2026-12-08T09:00:00'
    assert.equal(evaluateDependency(target, rows, runs).state, 'STALE PARENT', condition.value)
  }
})

test('condition labels respect existing nullable flags and leave unsupported combinations intact', () => {
  const legacy = { success: null, warning: true, error: false }
  assert.equal(dependencyCondition(legacy).value, 'OnSuccessOrWarning')
  assert.deepEqual(legacy, { success: null, warning: true, error: false })
  assert.equal(dependencyCondition({ success: false, warning: null, error: true }).value, 'OnErrorOrWarning')
  assert.equal(dependencyCondition({ success: true, warning: null, error: true }).value, 'Unconditional')
  for (const rules of [
    { success: false, warning: false, error: false },
    { success: false, warning: true, error: false },
    { success: true, warning: false, error: true }
  ]) assert.equal(dependencyCondition(rules), null)
})

test('canvas validates duplicate and transitive parent links across multiple parents without treating jobs as workflows', () => {
  const rows = addWorkflowParent(fresh(), 'wf2', { parentId: 'wf3' })
  assert.match(workflowParentIssue(rows, 'wf1', 'wf2'), /cycle/)
  assert.match(workflowParentIssue(removeWorkflowParent(rows, 'wf2'), 'wf1', 'wf2'), /cycle/)
  assert.match(workflowParentIssue(rows, 'wf3', 'wf2'), /cycle/)
  assert.match(workflowParentIssue(rows, 'wf2', 'wf3'), /already exists/)
  assert.match(workflowParentIssue(rows, 'wf1', 'wf1'), /own parent/)
  assert.match(workflowParentIssue(rows, 'wf1', 'wf2-job2'), /Choose a parent workflow/)
  assert.equal(workflowParentIssue(rows, 'wf2', 'wf1', 'wf2'), '')
  assert.equal(workflowParentIssue(fresh(), 'wf2', 'wf3'), '')
})

test('adding and removing parents keeps workflow identities, conditions and job assignments valid', () => {
  const original = fresh()
  const values = { parentId: 'wf3', trigger: 'DEP', success: true, warning: null, error: false,
    sql: 'SELECT TRUE', allow: false, parentMustBeNewer: true }
  let rows = addWorkflowParent(original, 'wf2', values)
  let links = rows.filter(row => !row.jobId && row.workflowId === 'wf2')
  assert.equal(links.length, 2)
  assert.equal(links[1].id.length, 36)
  assert.deepEqual(validateConfiguration(rows), [])
  assert.equal(links[1].sql, 'SELECT TRUE')
  assert.equal(links[1].allow, false)
  assert.deepEqual(rows.filter(row => row.jobId), original.filter(row => row.jobId))

  rows = removeWorkflowParent(rows, links[1].id)
  assert.deepEqual(rows, original)
  rows = addWorkflowParent(rows, 'wf2', values)
  rows = removeWorkflowParent(rows, 'wf2')
  assert.deepEqual(validateConfiguration(rows), [])
  assert.equal(rows.find(row => row.id === 'wf2').parentId, 'wf3')
  assert.equal(rows.find(row => row.id === 'wf2').sql, 'SELECT TRUE')
  assert.deepEqual(rows.filter(row => row.jobId), original.filter(row => row.jobId))

  rows = removeWorkflowParent(rows, 'wf2')
  const external = rows.find(row => row.id === 'wf2')
  for (const field of ['parentId', 'trigger', 'success', 'warning', 'error']) assert.equal(external[field], null)
  assert.equal(external.parentMustBeNewer, false)
  assert.equal(external.sql, '')
  assert.equal(external.allow, true)
  assert.deepEqual(validateConfiguration(rows), [])
  rows = addWorkflowParent(rows, 'wf2', { ...values, trigger: 'RUNNER' })
  assert.equal(rows.filter(row => !row.jobId && row.workflowId === 'wf2').length, 1)
  assert.equal(rows.find(row => row.id === 'wf2').trigger, 'RUNNER')
  assert.deepEqual(validateConfiguration(rows), [])
})

test('additional parents use DEP for every rule while duplicates and cycles are rejected', () => {
  const original = fresh()
  original.find(row => row.id === 'wf2').trigger = 'RUNNER'
  const rows = addWorkflowParent(original, 'wf2', { parentId: 'wf3', trigger: 'RUNNER' })
  assert.ok(rows.filter(row => !row.jobId && row.workflowId === 'wf2').every(row => row.trigger === 'DEP'))
  assert.deepEqual(validateConfiguration(rows), [])
  assert.ok(validateConfiguration(addWorkflowParent(rows, 'wf2', { parentId: 'wf3' })).some(error => error.message.includes('unique dependency')))
  assert.ok(validateConfiguration(addWorkflowParent(rows, 'wf1', { parentId: 'wf2', trigger: 'DEP' })).some(error => error.message.includes('cycle')))
})
test('example is valid; jobs may be reused across workflows but not repeated within one', () => {
  const rows = fresh()
  assert.deepEqual(validateConfiguration(rows), [])
  rows.push({ ...rows[3], id: 'duplicate' })
  assert.ok(validateConfiguration(rows).some(error => error.message.includes('only occur once')))
})
test('requires one entry job and rejects cycles and cross-workflow job parents', () => {
  const rows = fresh()
  rows[4].parentId = 'wf2'
  assert.ok(validateConfiguration(rows).some(error => error.message.includes('Exactly one')))
  rows[4].parentId = 'wf3-job2'
  assert.ok(validateConfiguration(rows).some(error => error.rowId === rows[4].id))
  rows[4].parentId = 'wf2-job2'
  rows[3].parentId = 'wf2-job3'
  assert.ok(validateConfiguration(rows).some(error => error.message.includes('cycle')))
})
test('workflow parents and trigger/status parent requirements are enforced', () => {
  const rows = fresh()
  rows[0].trigger = 'RUNNER'
  assert.ok(validateConfiguration(rows).some(error => error.message.includes('requires a parent')))
  rows[0].trigger = null
  rows[0].success = false
  assert.ok(validateConfiguration(rows).some(error => error.rowId === 'wf1'))
  rows[0].success = null
  rows[2].parentId = 'wf1-job1'
  assert.ok(validateConfiguration(rows).some(error => error.rowId === 'wf2'))
})
test('parent status flags select the actual outcome; null ignores and false rejects', () => {
  const rows = fresh(), runs = createRunPreview(rows, 'fresh'), target = rows[2]
  runs.wf1.status = 'WARNING'
  assert.equal(evaluateDependency(target, rows, runs).state, 'READY')
  runs.wf1.status = 'ERROR'
  assert.equal(evaluateDependency(target, rows, runs).state, 'BLOCKED')
  target.error = null
  assert.equal(evaluateDependency(target, rows, runs).state, 'READY')
  runs.wf1.status = 'RUNNING'
  assert.equal(evaluateDependency(target, rows, runs).state, 'WAITING')
})
test('entry job starts with workflow; reused job executions remain independent', () => {
  const rows = fresh(), runs = createRunPreview(rows)
  assert.notEqual(runs['wf2-job2'].runId, runs['wf3-job2'].runId)
  assert.notEqual(runs['wf2-job2'].workflowRunId, runs['wf3-job2'].workflowRunId)
  assert.equal(evaluateDependency(rows[4], rows, runs).state, 'READY')
  runs['wf2-job2'].status = 'WAITING'
  assert.equal(evaluateDependency(rows[3], rows, runs).state, 'READY')
  runs.wf2.status = 'WAITING'
  assert.equal(evaluateDependency(rows[3], rows, runs).state, 'WAITING')
})
test('ALLOW and SQL gate execution without mutating definitions', () => {
  const rows = fresh(), before = structuredClone(rows), runs = createRunPreview(rows), target = rows[7]
  assert.equal(evaluateDependency(target, rows, runs).state, 'SQL CHECK')
  assert.equal(evaluateDependency(target, rows, runs, { [target.id]: false }).state, 'SKIPPED')
  assert.equal(evaluateDependency(target, rows, runs, { [target.id]: true }).state, 'READY')
  assert.equal(evaluateDependency(target, rows, runs, { [target.id]: 'error' }).state, 'BLOCKED')
  assert.deepEqual(rows, before)
  target.allow = false
  assert.equal(evaluateDependency(target, rows, runs, { [target.id]: true }).state, 'SKIPPED')
  target.allow = true
  target.error = false
  assert.equal(evaluateDependency(target, rows, runs, { [target.id]: true }).state, 'BLOCKED')
})
test('old parent runs cannot release this execution; finished objects do not redispatch', () => {
  const rows = fresh(), runs = createRunPreview(rows, 'fresh')
  runs.wf1.status = 'SUCCESS'
  runs.wf2.parentRunId = 'old-parent-run'
  assert.equal(evaluateDependency(rows[2], rows, runs).state, 'WAITING')
  runs.wf2.status = 'SUCCESS'
  assert.equal(evaluateDependency(rows[2], rows, runs).state, 'FINISHED')
})

test('freshness compares parent completion strictly against child last start and allows a first run', () => {
  const rows = fresh(), runs = createRunPreview(rows, 'fresh'), target = rows[2]
  target.parentMustBeNewer = true
  runs.wf1.status = 'SUCCESS'
  runs.wf1.endedAt = '2026-11-17T09:00:00'
  assert.equal(evaluateDependency(target, rows, runs).state, 'READY')
  runs.wf2.lastStartedAt = '2026-11-17T09:00:00'
  assert.equal(evaluateDependency(target, rows, runs).state, 'STALE PARENT')
  runs.wf1.endedAt = '2026-11-17T09:00:01'
  assert.equal(evaluateDependency(target, rows, runs).state, 'READY')
  runs.wf1.endedAt = '2026-11-17T08:59:59'
  target.parentMustBeNewer = false
  assert.equal(evaluateDependency(target, rows, runs).state, 'READY')
})

test('every parent rule passes independently and secondary edges participate in cycle checks', () => {
  const rows = fresh()
  rows.push({ ...rows[2], id: 'wf2-other-rule', parentId: 'wf3', parentMustBeNewer: true })
  assert.deepEqual(validateConfiguration(rows), [])
  const runs = createRunPreview(rows, 'fresh')
  runs.wf1.status = 'SUCCESS'
  assert.equal(evaluateDependency(rows[2], rows, runs).state, 'WAITING')
  runs.wf3.status = 'SUCCESS'
  assert.equal(evaluateDependency(rows[2], rows, runs).state, 'READY')
  runs.wf2.lastStartedAt = '2026-11-17T09:00:00'
  runs.wf3.endedAt = '2026-11-17T08:00:00'
  assert.equal(evaluateDependency(rows[2], rows, runs).state, 'STALE PARENT')
  rows[5].parentId = 'wf2'
  assert.ok(validateConfiguration(rows).some(error => error.message.includes('cycle')))
})
