import test from 'node:test'
import assert from 'node:assert/strict'
import { dependencyWorkflowStatus, worksheetReferences, worksheetReferencePositions, workflowTechnologies } from './dependencyWorkflow.js'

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


test('worksheets expose only known direct parents and children outside actual membership', () => {
  const rules = [{ parentId: 'grandparent', workflowId: 'parent' }, { parentId: 'parent', workflowId: 'member' },
    { parentId: 'member', workflowId: 'child' }, { parentId: 'child', workflowId: 'grandchild' },
    { parentId: 'parent', workflowId: 'member' }, { parentId: 'missing', workflowId: 'member' },
    { parentId: 'hidden-member', workflowId: 'member' }]
  const members = new Set(['member', 'hidden-member'])
  const references = worksheetReferences(rules, members, new Set(['member']), new Set(['grandparent', 'parent', 'member', 'child', 'grandchild', 'hidden-member']))
  assert.deepEqual([...references].sort(), ['child', 'parent'])
  assert.equal(worksheetReferences(rules, members, new Set(), new Set(['parent', 'child'])).size, 0)
})

test('reference placement follows members without overlapping or mutating saved positions', () => {
  const nodes = ['parent', 'member', 'child', 'sibling'].map((id, index) => ({ id, position: { x: index * 250, y: 20 }, style: { width: 164, height: 138 } }))
  const before = structuredClone(nodes)
  const rules = [{ parentId: 'parent', workflowId: 'member' }, { parentId: 'member', workflowId: 'child' }, { parentId: 'member', workflowId: 'sibling' }]
  const positions = worksheetReferencePositions(nodes, rules, new Set(['member']), new Set(['parent', 'child', 'sibling']))
  assert.ok(positions.get('parent').x < nodes[1].position.x)
  assert.ok(positions.get('child').x > nodes[1].position.x + 164)
  assert.ok(Math.abs(positions.get('child').y - positions.get('sibling').y) >= 138)
  assert.deepEqual(nodes, before)
  nodes[1].position.x += 500
  const moved = worksheetReferencePositions(nodes, rules, new Set(['member']), new Set(['parent', 'child', 'sibling']))
  for (const id of positions.keys()) assert.equal(moved.get(id).x - positions.get(id).x, 500)
})
