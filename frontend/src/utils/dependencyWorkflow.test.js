import test from 'node:test'
import assert from 'node:assert/strict'
import { dependencyWorkflowStatus, workflowTechnologies } from './dependencyWorkflow.js'

test('workflow icons come from assigned jobs, including disabled jobs and reused definitions', () => {
  const rows = [
    { workflowId: 'dbt', jobId: 'models' }, { workflowId: 'sql', jobId: 'query' },
    { workflowId: 'mixed', jobId: 'models' }, { workflowId: 'mixed', jobId: 'query' },
    { workflowId: 'mixed', jobId: 'query' }, { workflowId: 'sql', jobId: null }
  ]
  const jobs = [{ JOB_ID: 'models', JOB_TYPE: 'DBT', IS_ENABLED: false }, { JOB_ID: 'query', JOB_TYPE: 'SQL' },
    { JOB_ID: 'unassigned', JOB_TYPE: 'DBT' }]
  assert.deepEqual([...workflowTechnologies(rows, jobs)], [['dbt', ['DBT']], ['sql', ['SQL']], ['mixed', ['DBT', 'SQL']]])
})

test('missing or other job definitions use a workflow symbol rather than a misleading technology', () => {
  assert.deepEqual([...workflowTechnologies([{ workflowId: 'a', jobId: 'missing' }, { workflowId: 'a', jobId: 'command' }],
    [{ JOB_ID: 'command', JOB_TYPE: 'COMMAND' }])], [['a', ['WORKFLOW']]])
  assert.deepEqual([...workflowTechnologies([], [])], [])
})

test('a current run overrides the previous result, while waiting and uncertainty remain distinct', () => {
  const workflow = { source: 'POSTGRES', run: { status: 'RUNNING' }, lastResult: { status: 'FAILED' }, planning: { status: 'RUNNING' } }
  assert.equal(dependencyWorkflowStatus(workflow).tone, 'running')
  assert.equal(dependencyWorkflowStatus({ ...workflow, run: { status: 'SUCCESS' }, planning: { status: 'WAITING' }, lastResult: { status: 'SUCCESS' } }).tone, 'waiting')
  assert.equal(dependencyWorkflowStatus({ ...workflow, run: { status: 'UNKNOWN' }, planning: { status: 'NEEDS REVIEW' } }).label, 'Run needs attention')
  assert.equal(dependencyWorkflowStatus(null).tone, 'neutral')
  assert.equal(dependencyWorkflowStatus({ source: 'POSTGRES', run: {}, planning: {} }).tone, 'neutral')
})

test('Snowflake and PostgreSQL use their authoritative completed results for the corner badge', () => {
  for (const [status, tone] of [['SUCCESS', 'success'], ['FAILED', 'failed'], ['WARNING', 'warning']]) {
    assert.equal(dependencyWorkflowStatus({ source: 'POSTGRES', run: {}, lastResult: { status }, planning: { status: 'NO PLAN' } }).tone, tone)
    assert.equal(dependencyWorkflowStatus({ run: { status } }).tone, tone)
  }
})
