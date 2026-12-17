import { test, expect } from '@playwright/test'

test('rename a built-in key and add an ordinary string parameter through Settings', async ({ page }) => {
  await page.addInitScript(() => { window.EventSource = class { addEventListener() {} close() {} } })
  const state = { writes: [], parameters: [{ instanceName: 'DEFAULT', parameterGroup: 'ENVIRONMENT',
    parameterKey: 'DATABASE', parameterRole: 'DATABASE', parameterValue: 'KUMO_DEV',
    valueType: 'STRING', activeFl: true, isSecret: false, description: '' }] }
  await page.route('**/api/**', async route => {
    const request = route.request(), path = new URL(request.url()).pathname
    let body = { ok: true }
    if (path === '/api/health') body = { ok: true, environment: 'DEV' }
    if (path === '/api/session') body = { ok: true, userName: 'TESTER', displayName: 'Tester' }
    if (path === '/api/application-parameters/items') {
      const payload = request.postDataJSON()
      state.writes.push({ method: request.method(), payload })
      if (request.method() === 'PATCH') {
        const row = state.parameters.find(p => p.parameterKey === payload.originalKey)
        Object.assign(row, { parameterKey: payload.parameterKey, parameterValue: payload.parameterValue })
      } else state.parameters.push(payload)
    }
    if (path === '/api/application-parameters') body = { ok: true, parameters: state.parameters }
    await route.fulfill({ json: body })
  })
  await page.goto('/?page=environmentSettings')
  await page.getByLabel('Parameter key DATABASE', { exact: true }).fill('MY_DATABASE')
  await expect(page.getByText('Routing role: DATABASE', { exact: true })).toBeVisible()
  await expect(page.getByText(/update its command references yourself/)).toBeVisible()
  await page.getByRole('button', { name: 'Save', exact: true }).click()
  await expect(page.getByLabel('Parameter key MY_DATABASE', { exact: true })).toHaveValue('MY_DATABASE')
  expect(state.writes[0]).toMatchObject({ method: 'PATCH', payload: {
    originalKey: 'DATABASE', parameterKey: 'MY_DATABASE', parameterRole: 'DATABASE', parameterValue: 'KUMO_DEV' } })
  await page.getByRole('button', { name: '+ Add parameter', exact: true }).click()
  const row = page.getByRole('row').filter({ has: page.getByLabel('Parameter key new', { exact: true }) })
  await row.getByLabel('Parameter key new', { exact: true }).fill('EXPORT_LABEL')
  await row.getByPlaceholder('Value', { exact: true }).fill("Daily O'Reilly export")
  await page.getByRole('button', { name: 'Save', exact: true }).click()
  await expect(page.getByLabel('Parameter key EXPORT_LABEL', { exact: true })).toHaveValue('EXPORT_LABEL')
  expect(state.writes[1]).toMatchObject({ method: 'POST', payload: {
    parameterKey: 'EXPORT_LABEL', parameterValue: "Daily O'Reilly export", valueType: 'STRING' } })
  expect(state.writes).toHaveLength(2)
})
