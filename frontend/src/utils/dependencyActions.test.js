import test from 'node:test'
import assert from 'node:assert/strict'
import { dependencyActions } from './dependencyActions.js'

const workflow = { IS_ENABLED: true, canRun: true, canRunWithChildren: true, graphId: 'graph', run: {} }
const context = { workflow, source: 'POSTGRES', runsEnabled: true, revision: 3, monitorRevision: 3 }

test('execution scopes have independent availability and configuration changes must be saved first', () => {
  assert.deepEqual(dependencyActions(context), { runOnly: '', runDownstream: '', recover: 'No recoverable execution is available for this workflow.', state: '' })
  const downstream = dependencyActions({ ...context, workflow: { ...workflow, canRunWithChildren: false, runWithChildrenUnavailable: 'Child has no jobs' } })
  assert.equal(downstream.runOnly, '')
  assert.equal(downstream.runDownstream, 'Child has no jobs')
  for (const reason of Object.values(dependencyActions({ ...context, rulesDirty: true }))) assert.match(reason, /Save or discard/)
  for (const reason of Object.values(dependencyActions({ ...context, monitorRevision: 4 }))) assert.match(reason, /Configuration changed/)
})

test('execution controls, disabled workflows and busy neighbours block runs while state remains editable', () => {
  assert.equal(dependencyActions({ ...context, runsEnabled: false }).state, '')
  assert.match(dependencyActions({ ...context, runsEnabled: false }).runOnly, /Execution controls/)
  const disabled = dependencyActions({ ...context, workflow: { ...workflow, IS_ENABLED: false } })
  assert.match(disabled.runDownstream, /Workflow is disabled/)
  assert.equal(disabled.state, '')
  assert.equal(dependencyActions({ ...context, workflow: { ...workflow, canRun: false, runUnavailable: 'Parent is running' } }).runOnly, 'Parent is running')
  for (const extra of [{ busy: true }, { unavailable: true }, { workflow: null }]) {
    assert.ok(Object.values(dependencyActions({ ...context, ...extra })).every(Boolean))
  }
})

test('native recovery can resume outstanding work and failed job recovery requires an eligible idle workflow', () => {
  const paused = { ...workflow, canRun: false, run: { recovery: { runId: 'run', canRecover: true } } }
  assert.equal(dependencyActions({ ...context, workflow: paused }).recover, '')
  const failed = { ...workflow, run: { recoveryPlan: { cascadeId: 'group', nodeId: 'node' } } }
  assert.equal(dependencyActions({ ...context, workflow: failed }).recover, '')
  assert.ok(dependencyActions({ ...context, workflow: { ...failed, canRun: false } }).recover)
  assert.ok(dependencyActions({ ...context, workflow: failed, runsEnabled: false }).recover)
  assert.ok(dependencyActions({ ...context, workflow: { ...workflow, run: { recoveryPlan: {} } } }).recover)
})

test('Snowflake never offers a scope or recovery that its execution API cannot honor', () => {
  const actions = dependencyActions({ ...context, source: 'SNOWFLAKE' })
  assert.equal(actions.runDownstream, '')
  assert.equal(actions.state, '')
  assert.match(actions.runOnly, /PostgreSQL/)
  assert.match(actions.recover, /PostgreSQL/)
})
