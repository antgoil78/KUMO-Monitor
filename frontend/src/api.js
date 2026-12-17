function kumoClientId() {
  let clientId = window.sessionStorage.getItem('kumoRealtimeClientId')
  if (!clientId) {
    clientId = window.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(16).slice(2)}`
    window.sessionStorage.setItem('kumoRealtimeClientId', clientId)
  }
  return clientId
}

async function requestJson(url, options = {}) {
  const { timeoutMs = 45000, ...fetchOptions } = options
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), timeoutMs)
  let response
  try {
    response = await fetch(url, {
      headers: { 'Content-Type': 'application/json', 'X-Kumo-Client-Id': kumoClientId(), ...(fetchOptions.headers || {}) },
      credentials: 'same-origin',
      signal: controller.signal,
      ...fetchOptions
    })
  } catch (err) {
    if (err.name === 'AbortError') {
      throw new Error(`Request timed out after ${Math.round(timeoutMs / 1000)}s: ${url}`)
    }
    throw err
  } finally {
    window.clearTimeout(timer)
  }
  const text = await response.text()
  let data = null
  try {
    data = text ? JSON.parse(text) : null
  } catch {
    const interrupted = /upstream connect error|disconnect\/reset before headers/i.test(text)
    const err = new Error(interrupted
      ? `Service connection interrupted (HTTP ${response.status}) while requesting ${url}.`
      : `Expected JSON from ${url} (HTTP ${response.status}), got: ${text.slice(0, 160)}`)
    err.status = response.status
    err.responseText = text.slice(0, 160)
    throw err
  }

  if (!response.ok) {
    const err = new Error(data?.error || data?.message || `Request failed with ${response.status}`)
    err.status = response.status
    err.data = data
    throw err
  }
  return data
}
let sessionRequest = null
let healthRequest = null

// The same editors use an explicit store; PostgreSQL failures never fall back
// to Snowflake and cannot accidentally save into the original catalog.
export function configurationApi(source) {
  if (source !== 'POSTGRES') return api
  const prefix = '/api/orchestration/task-engine/configuration'
  return {
    orchestrationConfiguration: () => requestJson(prefix),
    saveDependencyLayout: body => requestJson(`${prefix}/layout`, { method: 'PUT', body: JSON.stringify(body) }),
    dependencyLayout: () => requestJson(`${prefix}/layout`),
    orchestrationCatalog: () => requestJson(prefix),
    saveOrchestrationConfiguration: body => requestJson(prefix, { method: 'PUT', body: JSON.stringify(body) }),
    saveOrchestrationJobOrder: body => requestJson(`${prefix}/job-order`, { method: 'PUT', body: JSON.stringify(body) }),
    createOrchestrationJob: body => requestJson(`${prefix}/jobs`, { method: 'POST', body: JSON.stringify(body) }),
    createOrchestrationWorkflow: body => requestJson(`${prefix}/workflows`, { method: 'POST', body: JSON.stringify(body) }),
    updateOrchestrationWorkflow: (id, body) => requestJson(`${prefix}/workflows/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(body) }),
    updateOrchestrationJob: (id, body) => requestJson(`${prefix}/jobs/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(body) }),
    deleteOrchestrationWorkflow: (id, body) => requestJson(`${prefix}/workflows/${encodeURIComponent(id)}`, { method: 'DELETE', body: JSON.stringify(body) }),
    deleteOrchestrationJob: (id, body) => requestJson(`${prefix}/jobs/${encodeURIComponent(id)}`, { method: 'DELETE', body: JSON.stringify(body) })
  }
}

export const api = {
  batchControl: params => requestJson(`/api/lim/batch-control?${new URLSearchParams(params)}`, { timeoutMs: 120000 }),
  batchControlGroups: params => requestJson(`/api/lim/batch-control/groups?${new URLSearchParams(params)}`, { timeoutMs: 120000 }),
  health: () => {
    if (!healthRequest) {
      healthRequest = requestJson('/api/health', { timeoutMs: 10000 })
        .finally(() => { healthRequest = null })
    }
    return healthRequest
  },
  taskPrototypeStatus: () => requestJson('/api/orchestration/task-engine'),
  taskPrototypeSchedules: () => requestJson('/api/orchestration/task-engine/schedules'),
  taskPrototypeGraphs: () => requestJson('/api/orchestration/task-engine/graphs'),
  postgresMonitor: () => requestJson('/api/orchestration/task-engine/monitor'),
  postgresFlow: () => requestJson('/api/orchestration/task-engine/flow'),
  decisionPlans: params => requestJson(`/api/orchestration/task-engine/plans?${new URLSearchParams(params)}`),
  decisionPlan: id => requestJson(`/api/orchestration/task-engine/plans/${encodeURIComponent(id)}`),
  planDecisions: (id, params) => requestJson(`/api/orchestration/task-engine/plans/${encodeURIComponent(id)}/decisions?${new URLSearchParams(params)}`),
  workflowRunPlan: (id, workflowId, includeChildren) => requestJson(`/api/orchestration/task-engine/graphs/${encodeURIComponent(id)}/plan?${new URLSearchParams({ workflowId, includeChildren })}`),
  postgresLog: (workflowId, runId, jobId = '', snowflake = true) => requestJson(`/api/orchestration/task-engine/workflows/${encodeURIComponent(workflowId)}/runs/${encodeURIComponent(runId)}/log?${new URLSearchParams({ jobId, snowflake: String(snowflake) })}`),
  startTaskPrototypeGraph: (id, body) => requestJson(`/api/orchestration/task-engine/graphs/${id}/runs`, { method: 'POST', body: JSON.stringify(body) }),
  taskPrototypeCascade: id => requestJson(`/api/orchestration/task-engine/cascades/${id}`),
  cancelTaskPrototypeCascade: id => requestJson(`/api/orchestration/task-engine/cascades/${id}/cancel`, { method: 'POST' }),
  retryTaskPrototypeDispatch: id => requestJson(`/api/orchestration/task-engine/cascades/${id}/retry-dispatch`, { method: 'POST' }),
  recoverTaskPrototypeRun: id => requestJson(`/api/orchestration/task-engine/runs/${id}/recover`, { method: 'POST' }),
  jobRecoveryPlan: (cascadeId, nodeId) => requestJson(`/api/orchestration/task-engine/cascades/${cascadeId}/nodes/${nodeId}/recovery-plan`),
  recoverWorkflowJobs: (cascadeId, nodeId, previewToken) => requestJson(`/api/orchestration/task-engine/cascades/${cascadeId}/nodes/${nodeId}/recover-jobs`, { method: 'POST', body: JSON.stringify({ previewToken }) }),
  createTaskPrototypeSchedule: body => requestJson('/api/orchestration/task-engine/schedules', { method: 'POST', body: JSON.stringify(body) }),
  updateTaskPrototypeSchedule: (id, body) => requestJson(`/api/orchestration/task-engine/schedules/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  taskPrototypeRun: id => requestJson(`/api/orchestration/task-engine/runs/${id}`),
  submitTaskPrototype: plan => requestJson('/api/orchestration/task-engine/runs', { method: 'POST', body: JSON.stringify(plan) }),
  cancelTaskPrototype: id => requestJson(`/api/orchestration/task-engine/runs/${id}/cancel`, { method: 'POST' }),
  activity: () => requestJson('/api/activity', { timeoutMs: 5000 }),
  adminActivityLog: (limit = 500) => requestJson(`/api/admin/activity-log?limit=${limit}`, { timeoutMs: 5000 }),
  dashboard: () => requestJson('/api/dashboard', { timeoutMs: 8000 }),
  dashboardLimAttention: () => requestJson('/api/dashboard/lim-attention', { timeoutMs: 5 * 60 * 1000 }),
  updateBackendRefresh: (seconds) => requestJson('/api/settings/refresh', {
    method: 'PATCH',
    body: JSON.stringify({ seconds })
  }),
  engineSettings: () => requestJson('/api/settings/engine'),
  setEngineEnabled: enabled => requestJson('/api/settings/engine', {
    method: 'PATCH',
    body: JSON.stringify({ enabled })
  }),
  session: () => {
    if (!sessionRequest) {
      sessionRequest = requestJson('/api/session').then(data => {
        const user = String(data?.userName || '').trim()
        if (data?.ok === false || !user || ['UNKNOWN', 'UNIDENTIFIED'].includes(user.toUpperCase())) {
          throw new Error(data?.error || 'Snowflake has not identified your user yet.')
        }
        return data
      }).finally(() => { sessionRequest = null })
    }
    return sessionRequest
  },
  activeUsers: () => requestJson('/api/users/active'),
  snowflakePing: () => requestJson('/api/snowflake/ping'),
  monitor: () => requestJson('/api/monitor'),
  refreshMonitor: () => requestJson('/api/monitor/refresh', { method: 'POST' }),
  orchestrationFlow: () => requestJson('/api/orchestration/flow', { timeoutMs: 120000 }),
  orchestrationCatalog: () => requestJson('/api/orchestration/catalog', { timeoutMs: 120000 }),
  orchestrationConfiguration: () => requestJson('/api/orchestration/configuration', { timeoutMs: 120000 }),
  saveDependencyLayout: body => requestJson('/api/orchestration/configuration/layout', { method: 'PUT', body: JSON.stringify(body) }),
  dependencyLayout: () => requestJson('/api/orchestration/configuration/layout'),
  orchestrationEngine: () => requestJson('/api/orchestration/engine'),
  orchestrationMonitor: (refresh = false) => requestJson(`/api/orchestration/monitor${refresh ? '?refresh=1' : ''}`),
  setOrchestrationWorkflowState: (workflowId, enabled, expectedEnabled) => requestJson(`/api/orchestration/workflows/${encodeURIComponent(workflowId)}/state`, { method: 'PATCH', body: JSON.stringify({ enabled, expectedEnabled }), timeoutMs: 120000 }),
  setOrchestrationJobState: (jobId, enabled, expectedEnabled) => requestJson(`/api/orchestration/jobs/${encodeURIComponent(jobId)}/state`, { method: 'PATCH', body: JSON.stringify({ enabled, expectedEnabled }), timeoutMs: 120000 }),
  setOrchestrationSchedule: (workflowId, payload) => requestJson(`/api/orchestration/workflows/${encodeURIComponent(workflowId)}/schedule`, { method: 'PATCH', body: JSON.stringify(payload), timeoutMs: 120000 }),
  previewOrchestrationJobDag: jobId => requestJson(`/api/orchestration/jobs/${encodeURIComponent(jobId)}/dag-preview`, { method: 'POST', timeoutMs: 210000 }),
  orchestrationDag: (workflowId, runId = '', jobId = '') => requestJson(`/api/orchestration/workflows/${encodeURIComponent(workflowId)}/dag?${new URLSearchParams({ ...(runId ? { runId } : {}), ...(jobId ? { jobId } : {}) })}`),
  orchestrationLog: (workflowId, runId, jobId = '') => requestJson(`/api/orchestration/workflows/${encodeURIComponent(workflowId)}/log?${new URLSearchParams({ runId, ...(jobId ? { jobId } : {}) })}`),
  orchestrationHistory: (filters, refresh = false, source = 'SNOWFLAKE') => requestJson(`/api/orchestration/${source === 'POSTGRES' ? 'task-engine/' : ''}history?${new URLSearchParams({ ...filters, ...(refresh ? { refresh: '1' } : {}) })}`, { timeoutMs: 120000 }),
  orchestrationRuns: workflowId => requestJson(`/api/orchestration/workflows/${encodeURIComponent(workflowId)}/runs`),
  runOrchestrationWorkflow: (workflowId, payload) => requestJson(`/api/orchestration/workflows/${encodeURIComponent(workflowId)}/runs`, { method: 'POST', body: JSON.stringify(payload), timeoutMs: 120000 }),
  reconcileOrchestrationWorkflow: workflowId => requestJson(`/api/orchestration/workflows/${encodeURIComponent(workflowId)}/reconcile`, { method: 'POST' }),
  saveOrchestrationConfiguration: payload => requestJson('/api/orchestration/configuration', { method: 'PUT', body: JSON.stringify(payload), timeoutMs: 120000 }),
  saveOrchestrationJobOrder: payload => requestJson('/api/orchestration/job-order', { method: 'PUT', body: JSON.stringify(payload), timeoutMs: 120000 }),
  createOrchestrationWorkflow: payload => requestJson('/api/orchestration/workflows', { method: 'POST', body: JSON.stringify(payload), timeoutMs: 120000 }),
  updateOrchestrationWorkflow: (workflowId, payload) => requestJson(`/api/orchestration/workflows/${encodeURIComponent(workflowId)}`, { method: 'PATCH', body: JSON.stringify(payload), timeoutMs: 120000 }),
  deleteOrchestrationWorkflow: workflowId => requestJson(`/api/orchestration/workflows/${encodeURIComponent(workflowId)}`, { method: 'DELETE', timeoutMs: 120000 }),
  createOrchestrationJob: payload => requestJson('/api/orchestration/jobs', { method: 'POST', body: JSON.stringify(payload), timeoutMs: 120000 }),
  updateOrchestrationJob: (jobId, payload) => requestJson(`/api/orchestration/jobs/${encodeURIComponent(jobId)}`, { method: 'PATCH', body: JSON.stringify(payload), timeoutMs: 120000 }),
  deleteOrchestrationJob: jobId => requestJson(`/api/orchestration/jobs/${encodeURIComponent(jobId)}`, { method: 'DELETE', timeoutMs: 120000 }),
  dependencies: (workflowId = '') => requestJson(`/api/dependencies${workflowId ? `?workflowId=${encodeURIComponent(workflowId)}` : ''}`, { timeoutMs: 120000 }),
  createDependencyRule: (payload) => requestJson('/api/dependencies/rules', {
    method: 'POST',
    body: JSON.stringify(payload)
  }),
  updateDependencyRule: (payload) => requestJson('/api/dependencies/rules', {
    method: 'PATCH',
    body: JSON.stringify(payload)
  }),
  deleteDependencyRule: (payload) => requestJson('/api/dependencies/rules', {
    method: 'DELETE',
    body: JSON.stringify(payload)
  }),
  verifyDependencyRules: (workflowId) => requestJson('/api/dependencies/verify', {
    method: 'POST',
    body: JSON.stringify({ workflowId }),
    timeoutMs: 120000
  }),
  applicationParameters: () => requestJson('/api/application-parameters', { timeoutMs: 120000 }),
  createApplicationParameter: (payload) => requestJson('/api/application-parameters/items', { method: 'POST', body: JSON.stringify(payload), timeoutMs: 120000 }),
  updateApplicationParameter: (payload) => requestJson('/api/application-parameters/items', { method: 'PATCH', body: JSON.stringify(payload), timeoutMs: 120000 }),
  deleteApplicationParameter: (payload) => requestJson('/api/application-parameters/items', { method: 'DELETE', body: JSON.stringify(payload), timeoutMs: 120000 }),
  workflowRunLocks: () => requestJson('/api/workflow-run-locks', { timeoutMs: 12000 }),
  realtimeState: () => requestJson('/api/realtime/state', { timeoutMs: 5000 }),
  runWorkflow: (workflowId, workflowName = '', skipChildren = false, dbtCommandOverride = '') => requestJson(`/api/workflows/${encodeURIComponent(workflowId)}/run`, {
    method: 'POST',
    body: JSON.stringify({ triggerSource: 'MANUAL', workflowName, skipChildren, dbtCommandOverride })
  }),
  workflowDetail: (workflowId, options = {}) => requestJson(`/api/workflows/${encodeURIComponent(workflowId)}`, options),
  previewWorkflowCommand: definition => requestJson('/api/workflow-command-preview', {
    method: 'POST', body: JSON.stringify(definition)
  }),
  updateWorkflow: (workflowId, payload) => requestJson(`/api/workflows/${encodeURIComponent(workflowId)}`, {
    method: 'PATCH',
    body: JSON.stringify(payload)
  }),
  cloneWorkflow: (workflowId) => requestJson(`/api/workflows/${encodeURIComponent(workflowId)}/clone`, { method: 'POST' }),
  deleteWorkflow: (workflowId) => requestJson(`/api/workflows/${encodeURIComponent(workflowId)}`, { method: 'DELETE' }),
  setWorkflowEnabled: (workflowId, enabled) => requestJson(`/api/workflows/${encodeURIComponent(workflowId)}/workflow-enabled`, {
    method: 'POST',
    body: JSON.stringify({ enabled })
  }),
  setScheduleEnabled: (workflowId, enabled) => requestJson(`/api/workflows/${encodeURIComponent(workflowId)}/schedule-enabled`, {
    method: 'POST',
    body: JSON.stringify({ enabled })
  }),
  workflowHistory: (workflowId, limit = 100) => requestJson(`/api/workflows/${encodeURIComponent(workflowId)}/history?limit=${limit}`),
  workflowDag: (workflowId, runId = '') => {
    const params = new URLSearchParams({ _: String(Date.now()) })
    if (runId) params.set('runId', runId)
    return requestJson(`/api/workflows/${encodeURIComponent(workflowId)}/dag?${params.toString()}`, { cache: 'no-store' })
  },
  previewWorkflowDag: (workflowId, dbtCommand = '') => requestJson(`/api/workflows/${encodeURIComponent(workflowId)}/dag-preview`, {
    method: 'POST',
    body: JSON.stringify({ dbtCommand }),
    timeoutMs: 210000
  }),
  history: (limit = 200) => requestJson(`/api/history?limit=${limit}`),
  executionLog: (runId, workflowId = '') => requestJson(`/api/executions/${encodeURIComponent(runId)}/log${workflowId ? `?workflowId=${encodeURIComponent(workflowId)}` : ''}`),
  notifications: () => requestJson('/api/notification-admin'),
  updateWorkflowNotifications: (workflowId, payload) => requestJson(`/api/notification-workflows/${encodeURIComponent(workflowId)}`, {
    method: 'PATCH', body: JSON.stringify(payload)
  }),
  createNotificationGroup: (payload) => requestJson('/api/notification-groups', {
    method: 'POST',
    body: JSON.stringify(payload)
  }),
  updateNotificationGroup: (groupName, payload) => requestJson(`/api/notification-groups/${encodeURIComponent(groupName)}`, {
    method: 'PATCH',
    body: JSON.stringify(payload)
  }),
  deleteNotificationGroup: (groupName) => requestJson(`/api/notification-groups/${encodeURIComponent(groupName)}`, {
    method: 'DELETE'
  })
}

export function createKumoEventSource(onEvent, onError, options = {}) {
  if (typeof window === 'undefined' || typeof window.EventSource === 'undefined') {
    return null
  }

  const clientId = kumoClientId()
  const params = new URLSearchParams({ clientId, page: options.page || 'Unknown page', orchestrationSource: options.orchestrationSource || 'SNOWFLAKE' })
  const source = new window.EventSource(`/api/events?${params.toString()}`)
  const eventTypes = ['connected', 'heartbeat', 'orchestration_update', 'realtime_state', 'monitor_update', 'monitor_refresh_started', 'monitor_refresh_completed', 'workflow_run_requested', 'workflow_run_queued', 'workflow_run_status', 'workflow_run_failed']
  function handle(event) {
    try {
      const payload = event.data ? JSON.parse(event.data) : null
      onEvent?.(payload || { type: event.type, data: {} })
    } catch (err) {
      onError?.(err)
    }
  }

  eventTypes.forEach(type => source.addEventListener(type, handle))
  // SPCS ingress can delay the first streamed body chunk even after accepting
  // the SSE response. EventSource.open is the authoritative transport signal.
  source.onopen = () => onEvent?.({ type: 'connected', data: { ok: true, transport: 'eventsource' } })
  source.onerror = () => onError?.(new Error('Realtime event stream disconnected'))
  return source
}
