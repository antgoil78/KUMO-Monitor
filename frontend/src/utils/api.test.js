import test from 'node:test'
import assert from 'node:assert/strict'
import { configurationApi } from '../api.js'

function response(t, body, status = 200) {
  const previous = globalThis.window
  globalThis.window = { sessionStorage: { getItem: () => 'test-client' }, setTimeout, clearTimeout }
  t.after(() => { globalThis.window = previous })
  t.mock.method(globalThis, 'fetch', async () => new Response(body, { status }))
  return configurationApi('POSTGRES').orchestrationConfiguration()
}

test('SPCS proxy disconnects identify the interrupted connection, endpoint and HTTP status', async t => {
  const body = 'upstream connect error or disconnect/reset before headers. reset reason: connection termination'
  await assert.rejects(response(t, body, 503), error => {
    assert.match(error.message, /Service connection interrupted \(HTTP 503\)/)
    assert.match(error.message, /\/api\/orchestration\/task-engine\/configuration/)
    assert.equal(error.status, 503)
    assert.equal(error.responseText, body)
    return true
  })
})

test('unexpected non-JSON data retains its endpoint, status and diagnostic text', async t => {
  await assert.rejects(response(t, '<html>Temporary proxy error</html>', 502), error => {
    assert.match(error.message, /Expected JSON.*configuration \(HTTP 502\)/)
    assert.equal(error.status, 502)
    assert.equal(error.responseText, '<html>Temporary proxy error</html>')
    return true
  })
})

test('normal JSON responses and structured API errors keep their existing behavior', async t => {
  assert.deepEqual(await response(t, '{"ok":true,"revision":1}'), { ok: true, revision: 1 })
  await assert.rejects(response(t, '{"error":"Configuration changed"}', 409), error => {
    assert.equal(error.message, 'Configuration changed')
    assert.equal(error.status, 409)
    assert.deepEqual(error.data, { error: 'Configuration changed' })
    return true
  })
})
