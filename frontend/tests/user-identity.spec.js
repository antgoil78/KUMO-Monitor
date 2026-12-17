import { test, expect } from '@playwright/test'

async function setup(page, failure = null) {
  const state = { failure, user: 'ALICE', lookups: 0, requests: [], writes: [], errors: [] }
  await page.clock.install()
  await page.addInitScript(() => {
    window.__streams = []
    window.__visibility = 'visible'
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => window.__visibility })
    window.EventSource = class {
      constructor(url) { this.url = url; this.closed = false; window.__streams.push(this) }
      addEventListener() {}
      close() { this.closed = true }
    }
  })
  page.on('pageerror', error => state.errors.push(error.message))
  await page.route('**/api/**', async route => {
    const request = route.request(), path = new URL(request.url()).pathname
    state.requests.push({ path, client: request.headers()['x-kumo-client-id'] })
    if (request.method() !== 'GET') state.writes.push(path)
    let body = { ok: true }
    if (path === '/api/health') body = { ok: true, environment: 'DEV', taskPrototypeEnabled: true, postgresEnginePrimary: true }
    if (path === '/api/session') {
      state.lookups++
      if (state.failure === 'http') return route.fulfill({ status: 503, json: { error: 'Session unavailable' } })
      body = state.failure ? { ok: false, userName: 'UNKNOWN', error: 'Session unavailable' }
        : { ok: true, userName: state.user, displayName: state.user === 'ALICE' ? 'Alice' : 'Bob', roleName: 'TEST_ROLE' }
    }
    if (path === '/api/orchestration/task-engine/configuration') body = { ok: true, revision: 1, rows: [], workflows: [], jobs: [], revisions: [] }
    if (path === '/api/orchestration/task-engine/configuration/layout') body = { ok: true, revision: 0, layout: { positions: {}, notes: [] } }
    if (path === '/api/orchestration/task-engine/monitor') body = { ok: true, rows: [], submissions: [] }
    await route.fulfill({ json: body })
  })
  await page.goto('/?page=orchestrationDependencies')
  return state
}

for (const failure of ['http', 'unknown']) {
  test(`user bootstrap retries ${failure} failures before opening a named presence stream`, async ({ page }) => {
    const state = await setup(page, failure)
    const notice = page.getByRole('alert').filter({ hasText: 'Could not resolve your Snowflake user' })
    await expect(notice).toBeVisible()
    await expect(page.getByText('Resolving Snowflake user…')).toBeVisible()
    expect(await page.evaluate(() => window.__streams.length)).toBe(0)
    expect(state.requests.some(item => item.path.startsWith('/api/orchestration/'))).toBe(false)
    state.failure = null
    await page.clock.runFor(3500)
    await expect(page.getByRole('heading', { name: 'Dependency configuration', exact: true })).toBeVisible()
    await expect(page.locator('.sidebar-user')).toContainText('Alice')
    expect(await page.evaluate(() => window.__streams.length)).toBe(1)
    const client = state.requests.find(item => item.path === '/api/session').client
    expect(new URL(await page.evaluate(() => window.__streams[0].url), 'http://localhost').searchParams.get('clientId')).toBe(client)
    await expect(notice).toBeVisible()
    await notice.getByRole('button', { name: 'Dismiss error', exact: true }).click()
    await expect(notice).toHaveCount(0)
    expect(state.writes).toEqual([]); expect(state.errors).toEqual([])
  })
}

test('reconnecting after a server restart registers identity again and preserves the open editor', async ({ page }) => {
  const state = await setup(page)
  const search = page.getByRole('combobox', { name: 'Search dependency canvas' })
  await expect(search).toBeVisible(); await search.fill('Keep my current filter')
  const lookups = state.lookups
  state.failure = 'unknown'
  await page.evaluate(() => window.__streams.at(-1).onerror())
  await page.clock.runFor(3500)
  await expect(page.getByRole('alert')).toContainText('Session unavailable')
  await expect(search).toHaveValue('Keep my current filter')
  expect(state.lookups).toBeGreaterThan(lookups)
  expect(await page.evaluate(() => window.__streams.every(item => item.closed))).toBe(true)
  state.failure = null
  await page.clock.runFor(3500)
  await expect(search).toHaveValue('Keep my current filter')
  await expect.poll(() => page.evaluate(() => window.__streams.length)).toBe(2)
  expect(await page.evaluate(() => window.__streams.at(-1).closed)).toBe(false)
  expect(state.writes).toEqual([]); expect(state.errors).toEqual([])
})

test('a changed Snowflake user replaces the old named stream and periodic renewal remains lightweight', async ({ page }) => {
  const state = await setup(page)
  await expect(page.locator('.sidebar-user')).toContainText('Alice')
  state.user = 'BOB'
  const reads = state.lookups
  await page.evaluate(() => window.dispatchEvent(new Event('focus')))
  await expect(page.locator('.sidebar-user')).toContainText('Bob')
  expect(state.lookups).toBeGreaterThan(reads)
  expect(await page.evaluate(() => window.__streams[0].closed)).toBe(true)
  await expect.poll(() => page.evaluate(() => window.__streams.length)).toBe(2)
  const renewed = state.lookups
  await page.clock.fastForward(240100)
  await expect.poll(() => state.lookups).toBeGreaterThan(renewed)
  await expect.poll(() => page.evaluate(() => window.__streams.length)).toBe(2)
  expect(state.writes).toEqual([]); expect(state.errors).toEqual([])
})

test('returning from a hidden tab verifies identity before reopening presence', async ({ page }) => {
  const state = await setup(page)
  await expect(page.locator('.dependency-canvas')).toBeVisible()
  await page.evaluate(() => { window.__visibility = 'hidden'; document.dispatchEvent(new Event('visibilitychange')) })
  expect(await page.evaluate(() => window.__streams[0].closed)).toBe(true)
  state.failure = 'unknown'
  await page.evaluate(() => { window.__visibility = 'visible'; document.dispatchEvent(new Event('visibilitychange')) })
  await expect(page.getByRole('alert')).toContainText('Session unavailable')
  expect(await page.evaluate(() => window.__streams.length)).toBe(1)
  state.failure = null
  await page.clock.runFor(3500)
  await expect.poll(() => page.evaluate(() => window.__streams.length)).toBe(2)
  await expect(page.locator('.sidebar-user')).toContainText('Alice')
  expect(state.writes).toEqual([]); expect(state.errors).toEqual([])
})
