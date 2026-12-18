import test from 'node:test'
import assert from 'node:assert/strict'
import { DependencySession, dependencyDocument, documentRows, changes, applyChanges, same } from './dependencyCollaboration.js'
import { addWorkflowParent, removeWorkflowParent, validateConfiguration } from './orchestrationDependencies.js'

const row = id => ({ id, workflowId: id, name: id, jobId: null, parentId: null, trigger: null, success: null, warning: null, error: null, sql: '', allow: true, parentMustBeNewer: false, issue: '' })
const point = (x, y = 0) => ({ x, y })
const note = { id: 'note:one', position: point(10), text: 'Original', color: '#53d397', width: 300, height: 200 }
function fixture() {
  const server = { catalog: { rows: ['a', 'b', 'c'].map(row), revision: 1 }, visual: { revision: 1, layout: { positions: { a: point(1), b: point(2), c: point(3) }, notes: [note], views: [] } }, writes: [] }
  const conflict = () => Object.assign(Error('Changed'), { status: 409 })
  const api = {
    orchestrationConfiguration: async () => structuredClone(server.catalog), dependencyLayout: async () => structuredClone(server.visual),
    saveOrchestrationConfiguration: async body => {
      if (body.revision !== server.catalog.revision) throw conflict()
      server.writes.push('rules'); server.catalog = { ...server.catalog, revision: body.revision + 1, rows: structuredClone(body.rows) }; return structuredClone(server.catalog)
    },
    saveDependencyLayout: async body => {
      if (body.revision !== server.visual.revision) throw conflict()
      if (server.failLayout) throw Error('Offline')
      server.writes.push('layout'); server.visual = { revision: body.revision + 1, layout: structuredClone(body.layout) }; return structuredClone(server.visual)
    }
  }
  const editor = new DependencySession(api)
  const move = (id, x) => editor.setLayout({ ...editor.snapshot().layout, positions: { ...editor.snapshot().layout.positions, [id]: point(x) } })
  const remoteMove = (id, x) => { server.visual.layout.positions[id] = point(x); server.visual.revision++ }
  return { server, api, editor, move, remoteMove }
}

test('loading and live refresh never save or create undo entries', async () => {
  const { editor, server, remoteMove } = fixture()
  await editor.refresh(); remoteMove('b', 20); await editor.refresh()
  assert.equal(editor.snapshot().layout.positions.b.x, 20)
  assert.equal(editor.snapshot().canUndo, false); assert.deepEqual(server.writes, [])
})
test('initial live update failures stay silent through five retries, with a three-second delay', async t => {
  const { editor, api } = fixture()
  let now = 1000, attempts = 0
  t.mock.method(Date, 'now', () => now)
  api.orchestrationConfiguration = async () => { attempts++; throw Error('Connection interrupted') }
  await editor.refresh()
  assert.equal(editor.snapshot().loading, true)
  assert.equal(editor.snapshot().syncError, '')
  for (let retry = 1; retry <= 5; retry++) {
    now += 2999
    await editor.refresh()
    assert.equal(attempts, retry, 'focus/online refreshes must not bypass the delay')
    now++
    await editor.refresh()
    assert.equal(attempts, retry + 1)
    assert.equal(editor.snapshot().syncError, retry === 5 ? 'Connection interrupted' : '')
    assert.equal(editor.snapshot().loading, retry < 5)
  }
})
test('silent recovery preserves the canvas and unsaved edits, and resets the retry budget', async t => {
  const { editor, api, server, move } = fixture()
  let now = 1000
  t.mock.method(Date, 'now', () => now)
  await editor.refresh(); move('a', 30)
  const read = api.dependencyLayout
  api.dependencyLayout = async () => { throw Error('Layout unavailable') }
  for (let attempt = 0; attempt < 5; attempt++) {
    await editor.refresh(); now += 3000
    assert.equal(editor.snapshot().syncError, '')
    assert.equal(editor.snapshot().loading, false)
    assert.equal(editor.snapshot().layout.positions.a.x, 30)
  }
  api.dependencyLayout = read
  await editor.refresh()
  api.dependencyLayout = async () => { throw Error('Another interruption') }
  await editor.refresh()
  assert.equal(editor.snapshot().syncError, '')
  assert.equal(editor.syncFailures, 1)
  assert.equal(editor.snapshot().dirty, true)
  assert.equal(editor.snapshot().canUndo, true)
  assert.deepEqual(server.writes, [])
})
test('paused refreshes do not consume retries and recovery continues after the error is reported', async t => {
  const { editor, api } = fixture()
  let now = 1000
  t.mock.method(Date, 'now', () => now)
  const read = api.orchestrationConfiguration
  api.orchestrationConfiguration = async () => { throw Error('Offline') }
  await editor.refresh(() => false)
  assert.equal(editor.syncFailures, 0)
  for (let attempt = 0; attempt < 6; attempt++) { await editor.refresh(); now += 3000 }
  assert.equal(editor.snapshot().syncError, 'Offline')
  api.orchestrationConfiguration = read
  await editor.refresh()
  assert.equal(editor.snapshot().syncError, '')
  assert.equal(editor.snapshot().loading, false)
  assert.equal(editor.snapshot().rows.length, 3)
})
test('autosave writes a completed layout edit and undo preserves another user’s move', async () => {
  const { editor, server, move, remoteMove } = fixture()
  await editor.refresh(); move('a', 10); await editor.flush()
  assert.deepEqual(server.writes, ['layout']); assert.equal(editor.snapshot().dirty, false)
  remoteMove('b', 30); await editor.refresh(); editor.undo(); await editor.flush()
  assert.deepEqual(server.visual.layout.positions, { a: point(1), b: point(30), c: point(3) })
  assert.equal(editor.snapshot().canUndo, false)
})
test('unsaved distinct moves merge and a live refresh retains local edits', async () => {
  const { editor, server, move, remoteMove } = fixture()
  await editor.refresh(); move('a', 10); remoteMove('b', 30); await editor.refresh()
  assert.equal(editor.snapshot().layout.positions.a.x, 10); assert.equal(editor.snapshot().conflicts, 0)
  await editor.flush(); assert.equal(server.visual.layout.positions.b.x, 30)
})
test('simultaneous moves of one object require explicit conflict resolution', async () => {
  const { editor, server, move, remoteMove } = fixture()
  await editor.refresh(); move('a', 10); remoteMove('a', 20); await editor.flush()
  assert.equal(editor.snapshot().conflicts, 1); assert.deepEqual(server.writes, [])
  editor.resolve(false); await editor.flush()
  assert.equal(editor.snapshot().layout.positions.a.x, 20); assert.equal(editor.snapshot().dirty, false)
  move('a', 40); remoteMove('a', 50); await editor.flush(); editor.resolve(true); await editor.flush()
  assert.equal(server.visual.layout.positions.a.x, 40)
})
test('undo cannot silently overwrite a later edit to the same object', async () => {
  const { editor, server, move, remoteMove } = fixture()
  await editor.refresh(); move('a', 10); await editor.flush(); remoteMove('a', 50); await editor.refresh()
  editor.undo(); assert.equal(editor.snapshot().conflicts, 1)
  await editor.flush(); assert.equal(server.visual.layout.positions.a.x, 50)
  editor.resolve(false); assert.equal(editor.snapshot().layout.positions.a.x, 50)
})
test('rules save independently and preserve remote definitions and job assignments', async () => {
  const { editor, server } = fixture()
  await editor.refresh()
  editor.setRows(rows => rows.map(item => item.id === 'c' ? { ...item, parentId: 'a', trigger: 'DEP' } : item))
  server.catalog.rows[1].allow = false
  server.catalog.rows[0].name = 'Renamed remotely'
  server.catalog.rows.push({ ...row('assignment'), workflowId: 'a', jobId: 'job', parentId: 'a', trigger: 'DEP' })
  server.catalog.revision++
  await editor.flush()
  assert.equal(server.catalog.rows.find(item => item.id === 'b').allow, false)
  assert.equal(server.catalog.rows.find(item => item.id === 'a').name, 'Renamed remotely')
  assert.equal(server.catalog.rows.find(item => item.id === 'c').parentId, 'a')
  assert.equal(server.catalog.rows.find(item => item.jobId === 'job').parentId, 'a')
  assert.deepEqual(server.writes, ['rules'])
})
test('concurrent parent rules for one workflow conflict instead of replacing each other', async () => {
  const { editor, server } = fixture()
  await editor.refresh()
  editor.setRows(rows => rows.map(item => item.id === 'c' ? { ...item, parentId: 'a', trigger: 'DEP' } : item))
  server.catalog.rows[2] = { ...server.catalog.rows[2], parentId: 'b', trigger: 'DEP' }; server.catalog.revision++
  await editor.flush(); assert.equal(editor.snapshot().conflicts, 1); assert.deepEqual(server.writes, [])
})
test('a revision race retries with the new revision and retains both users’ edits', async () => {
  const { editor, api, server, move, remoteMove } = fixture()
  await editor.refresh(); move('a', 10)
  const save = api.saveDependencyLayout
  api.saveDependencyLayout = async body => { api.saveDependencyLayout = save; remoteMove('b', 40); return save(body) }
  await editor.flush(); assert.equal(editor.snapshot().dirty, true)
  await editor.flush(); assert.equal(editor.snapshot().dirty, false)
  assert.equal(server.visual.layout.positions.a.x, 10); assert.equal(server.visual.layout.positions.b.x, 40)
})
test('partial save failures retain pending layout and never resave successful rules', async () => {
  const { editor, server, move } = fixture()
  await editor.refresh(); move('a', 10)
  editor.setRows(rows => rows.map(item => item.id === 'c' ? { ...item, parentId: 'a', trigger: 'DEP' } : item))
  server.failLayout = true; await editor.flush()
  assert.deepEqual(server.writes, ['rules']); assert.equal(editor.snapshot().dirty, true)
  assert.equal(editor.snapshot().error, 'Offline')
  server.failLayout = false; editor.retryAt = 0; await editor.flush()
  assert.deepEqual(server.writes, ['rules', 'layout']); assert.equal(editor.snapshot().dirty, false)
})
test('deleted notes are not resurrected by a concurrent text edit without resolution', async () => {
  const { editor, server } = fixture()
  await editor.refresh()
  editor.setLayout({ ...editor.snapshot().layout, notes: [{ ...note, text: 'Mine' }] })
  server.visual.layout.notes = []; server.visual.revision++
  await editor.flush(); assert.equal(editor.snapshot().conflicts, 1)
  assert.equal(editor.snapshot().layout.notes[0].position.x, 10)
  editor.resolve(false); await editor.flush()
  assert.deepEqual(editor.snapshot().layout.notes, []); assert.deepEqual(server.writes, [])
})
test('undo of a note creation preserves notes added by another user', async () => {
  const { editor, server } = fixture()
  await editor.refresh()
  editor.setLayout({ ...editor.snapshot().layout, notes: [note, { ...note, id: 'note:mine' }] }); await editor.flush()
  server.visual.layout.notes.push({ ...note, id: 'note:theirs' }); server.visual.revision++
  await editor.refresh(); editor.undo(); await editor.flush()
  assert.deepEqual(server.visual.layout.notes.map(item => item.id), ['note:one', 'note:theirs'])
})
test('initial positions are not saved until an edit, and undo returns to that position', async () => {
  const { editor, server, move } = fixture()
  server.visual.layout.positions = {}
  await editor.refresh()
  editor.setLayout({ ...editor.snapshot().layout, positions: { a: point(5), b: point(6), c: point(7) } }, true)
  await editor.refresh(); assert.equal(editor.snapshot().dirty, false); assert.deepEqual(server.writes, [])
  move('a', 10); await editor.flush(); editor.undo(); await editor.flush()
  assert.equal(server.visual.layout.positions.a.x, 5)
})
test('late responses after leaving the page cannot update the editor or write', async () => {
  const { editor, api, server } = fixture()
  let release
  api.orchestrationConfiguration = () => new Promise(resolve => { release = () => resolve(structuredClone(server.catalog)) })
  const pending = editor.refresh(); editor.alive = false; release(); await pending
  assert.equal(editor.catalog, undefined); assert.deepEqual(server.writes, [])
})
test('object ordering and server regenerated connection IDs do not create edits', () => {
  assert.equal(same({ a: 1, b: 2 }, { b: 2, a: 1 }), true)
  const rows = [row('a'), { ...row('b'), parentId: 'a', trigger: 'DEP' }]
  const layout = { positions: {}, notes: [] }
  const document = dependencyDocument(rows, layout)
  assert.deepEqual(changes(document, dependencyDocument(documentRows(document, { rows }), layout)), [])
  assert.deepEqual(applyChanges(document, []).value, document)
})

test('changing rules persists initial positions and retries that layout after a partial failure', async () => {
  const { editor, server } = fixture()
  server.visual.layout.positions = {}
  await editor.refresh()
  editor.setLayout({ ...editor.snapshot().layout, positions: { a: point(5), b: point(6), c: point(7) } }, true)
  editor.setRows(rows => rows.map(item => item.id === 'c' ? { ...item, parentId: 'a', trigger: 'DEP' } : item))
  server.failLayout = true; await editor.flush()
  assert.deepEqual(server.writes, ['rules']); assert.equal(editor.snapshot().dirty, true)
  server.failLayout = false; editor.retryAt = 0; await editor.refresh(); await editor.flush()
  assert.deepEqual(server.writes, ['rules', 'layout']); assert.equal(server.visual.layout.positions.a.x, 5)
})
test('edits to different objects in one named worksheet merge and undo preserves memberships', async () => {
  const { editor, server } = fixture()
  server.visual.layout.views = [{ id: 'view:one', name: 'Daily', workflowIds: ['a','b'], positions: { a: point(1), b: point(2) }, notes: [note] }]
  await editor.refresh()
  const layout = editor.snapshot().layout
  layout.views[0].positions.a = point(20); editor.setLayout(layout)
  server.visual.layout.views[0].positions.b = point(30)
  server.visual.layout.views[0].workflowIds.push('c'); server.visual.revision++
  await editor.flush(); editor.undo(); await editor.flush()
  assert.equal(server.visual.layout.views[0].positions.a.x, 1)
  assert.equal(server.visual.layout.views[0].positions.b.x, 30)
  assert.deepEqual(server.visual.layout.views[0].workflowIds, ['a','b','c'])
})
test('using shared changes removes only the conflicting edit from undo history', async () => {
  const { editor, move, remoteMove } = fixture()
  await editor.refresh(); move('b', 30); await editor.flush(); move('a', 20); remoteMove('a', 50)
  await editor.flush(); editor.resolve(false)
  assert.equal(editor.snapshot().canUndo, true)
  editor.undo(); await editor.flush()
  assert.equal(editor.snapshot().layout.positions.b.x, 2)
  assert.equal(editor.snapshot().layout.positions.a.x, 50)
})

test('new parent connections use stable UUIDs accepted by the existing save API', async () => {
  const { editor } = fixture()
  await editor.refresh()
  editor.setRows(rows => [...rows.map(item => item.id === 'c' ? { ...item, parentId: 'a', trigger: 'DEP' } : item), { ...row('new-parent'), workflowId: 'c', name: 'c', parentId: 'b', trigger: 'DEP' }])
  const id = editor.snapshot().rows.find(item => item.workflowId === 'c' && item.parentId === 'b').id
  assert.match(id, /^[0-9a-f-]{36}$/)
  assert.equal(editor.snapshot().rows.find(item => item.workflowId === 'c' && item.parentId === 'b').id, id)
  await editor.flush(); assert.equal(editor.snapshot().dirty, false)
})
test('adding an earlier-sorting parent keeps connection IDs unique when the original primary rule moves', async () => {
  const { editor, server } = fixture()
  server.catalog.rows[1] = { ...row('b'), parentId: 'c', trigger: 'DEP' }
  const job = { ...row('assignment'), workflowId: 'b', jobId: 'job', parentId: 'b', trigger: 'DEP' }
  server.catalog.rows.push(job)
  await editor.refresh()
  editor.setRows(rows => addWorkflowParent(rows, 'b', { parentId: 'a', trigger: 'DEP' }))
  const added = editor.snapshot().rows
  assert.equal(new Set(added.map(row => row.id)).size, added.length)
  assert.deepEqual(validateConfiguration(added), [])
  const originalId = added.find(row => row.workflowId === 'b' && row.parentId === 'c').id
  assert.notEqual(originalId, 'b')
  await editor.flush(); await editor.refresh()
  assert.equal(editor.snapshot().rows.find(row => row.workflowId === 'b' && row.parentId === 'c').id, originalId)
  editor.setRows(rows => removeWorkflowParent(rows, 'b'))
  assert.deepEqual(validateConfiguration(editor.snapshot().rows), [])
  await editor.flush()
  assert.deepEqual(server.catalog.rows.filter(row => row.workflowId === 'b' && !row.jobId).map(row => row.parentId), ['c'])
  assert.deepEqual(server.catalog.rows.find(row => row.jobId), job)
  assert.deepEqual(server.writes, ['rules', 'rules'])
})
test('notes save on an empty canvas without trying to save an empty workflow catalog', async () => {
  const { editor, server } = fixture()
  server.catalog.rows = []
  await editor.refresh(); editor.setLayout({ positions: {}, notes: [note], views: [] }); await editor.flush()
  assert.equal(editor.snapshot().error, '')
  assert.deepEqual(server.writes, ['layout'])
})


test('layout conflicts and undo conflicts identify the last shared editor', async () => {
  const { editor, server, move, remoteMove } = fixture()
  await editor.refresh(); move('a', 10); remoteMove('a', 20); server.visual.updated_by = 'Bob'
  await editor.flush()
  assert.deepEqual(editor.snapshot().conflictUsers, ['Bob'])
  editor.resolve(false)
  assert.deepEqual(editor.snapshot().conflictUsers, [])
  move('a', 30); await editor.flush(); remoteMove('a', 40); server.visual.updated_by = 'Alice'
  await editor.refresh(); editor.undo()
  assert.deepEqual(editor.snapshot().conflictUsers, ['Alice'])
})

test('rule conflicts use the graph revision author and never borrow the layout author', async () => {
  const { editor, server } = fixture()
  await editor.refresh()
  editor.setRows(rows => rows.map(item => item.id === 'c' ? { ...item, parentId: 'a', trigger: 'DEP' } : item))
  server.catalog.rows[2].parentId = 'b'; server.catalog.revision++
  server.catalog.revisions = [{ revision: 2, changed_by: 'Charlie' }]
  server.visual.updated_by = 'Bob'
  await editor.flush()
  assert.deepEqual(editor.snapshot().conflictUsers, ['Charlie'])
})
