import { useEffect, useMemo, useRef, useState } from 'react'
import { api } from '../api.js'
import PageHeader from '../components/PageHeader.jsx'
import StatusBadge, { statusKind } from '../components/StatusBadge.jsx'
import ProgressBar from '../components/ProgressBar.jsx'
import LoadingState, { LoadingSpinner } from '../components/LoadingState.jsx'
import { formatDateTime } from '../utils/time.js'
import { dashboardOverview } from '../utils/dashboard.js'

function percent(value, total) {
  if (!total) return 0
  return Math.round((value / total) * 100)
}

let dashboardCache = null
const refreshOptions = [5, 10, 30, 60, 120]

function MetricCard({ label, value, delta, tone, icon, footer }) {
  return (
    <div className="vision-card metric-card">
      <div className="metric-copy">
        <span className="metric-label">{label}</span>
        <div className="metric-value-row">
          <strong>{value}</strong>
          {delta && <span className={`metric-delta ${tone || ''}`}>{delta}</span>}
        </div>
        {footer && <span className="metric-footer">{footer}</span>}
      </div>
      <div className={`metric-icon ${tone || ''}`}>{icon}</div>
    </div>
  )
}

function HealthCheck({ label, detail, ok, tone }) {
  const computedTone = tone || (ok ? 'success' : 'failed')
  return (
    <div className="health-row">
      <span className={`health-led ${computedTone}`} />
      <div><strong>{label}</strong><span>{detail}</span></div>
    </div>
  )
}

function ActiveUsersCard({ users = [], currentUserName }) {
  const normalized = Array.isArray(users) ? users : []

  return (
    <div className="vision-card identity-card active-users-card">
      <div className="card-title-row identity-title-row">
        <div>
          <h3>Current logged-in users</h3>
          <span>Application session registry</span>
        </div>
        <strong className="active-user-count">{normalized.length}</strong>
      </div>

      <div className="active-user-list">
        {normalized.length === 0 ? (
          <div className="soft-empty">No active users have been registered yet.</div>
        ) : normalized.map(user => {
          const displayName = user.displayName || user.userName || 'Unknown user'
          const isCurrent = String(user.userName || '').toUpperCase() === String(currentUserName || '').toUpperCase()
          return (
            <div className={`active-user-row ${isCurrent ? 'current' : ''}`} key={user.userName || displayName}>
              <div className="active-user-avatar">{displayName.slice(0, 1).toUpperCase()}</div>
              <div className="active-user-main">
                <strong>{displayName}</strong>
                <span>{user.roleName || 'Unknown role'}</span>
                <small>Last seen {formatDateTime(user.lastSeenAt)}</small>
              </div>
              {isCurrent && <em>You</em>}
            </div>
          )
        })}
      </div>
    </div>
  )
}

function WorkflowActivity({ workflow }) {
  if (!workflow) return null
  const kind = statusKind(workflow.lastStatus)
  return (
    <div className="activity-row">
      <span className={`activity-dot ${kind}`} />
      <div>
        <strong>{workflow.workflowName}</strong>
        <span>{formatDateTime(workflow.lastStartTime)} · {workflow.workflowGroup || 'Ungrouped'}</span>
      </div>
      <StatusBadge status={workflow.lastStatus} />
    </div>
  )
}

function LimAttentionCard({ data, loading, error, onOpen, onRefresh }) {
  const summary = data?.summary || {}
  const attention = data?.attention || []
  const hasAttention = Boolean(data?.hasAttention)
  return (
    <div className={`vision-card lim-attention-card ${hasAttention ? 'has-attention' : 'clear'}`}>
      <div className="card-title-row">
        <div>
          <span className="eyebrow">LIM ingestion control</span>
          <h3>{loading ? <><LoadingSpinner label="Checking ingestion readiness" /> Checking ingestion readiness…</> : error ? 'Readiness unavailable' : !data ? 'Readiness not checked' : hasAttention ? 'Ingestion needs attention' : 'Ingestion is ready'}</h3>
          <span>LIM readiness is separate from workflow engine health.</span>
        </div>
        <strong className="lim-attention-count">{loading ? '—' : Number(summary.attentionGroups || 0) + Number(summary.missingGroups || 0)}</strong>
      </div>
      {error ? <div className="alert error">LIM control unavailable: {error}</div> : <>
        <div className="lim-attention-stats">
          <div><strong>{summary.totalGroups || 0}</strong><span>Monitored groups</span></div>
          <div><strong>{summary.attentionGroups || 0}</strong><span>Attention</span></div>
          <div><strong>{summary.missingGroups || 0}</strong><span>Missing files</span></div>
          <div><strong>{summary.readyGroups || 0}</strong><span>Ready</span></div>
        </div>
        <div className="lim-attention-list">
          {!loading && data && attention.length === 0 && <div className="lim-attention-clear"><i /> No ingestion attention detected.</div>}
          {attention.slice(0, 4).map(item => <div className="lim-attention-row" key={`${item.groupName}-${item.subjectArea}`}>
            <i />
            <div><strong>{item.groupName || 'Unknown group'}</strong><span>{item.subjectArea || 'Unknown area'} · {item.statusLabel || item.statusKind}</span></div>
          </div>)}
        </div>
      </>}
      {!data && !error && !loading && <div className="soft-empty">Check readiness when needed.</div>}
      <button type="button" className="small-button" disabled={loading} onClick={onRefresh} title="Load current ingestion readiness from Snowflake.">Check LIM readiness</button>
      <button type="button" className="small-button lim-attention-open" onClick={onOpen}>Open LIM Ingestion</button>
    </div>
  )
}

function TinyBarChart({ workflows }) {
  const groups = useMemo(() => {
    const map = new Map()
    workflows.forEach(w => {
      const group = w.workflowGroup || 'Other'
      if (!map.has(group)) map.set(group, { group, total: 0, success: 0, failed: 0, running: 0 })
      const item = map.get(group)
      item.total += 1
      const kind = statusKind(w.lastStatus)
      if (kind === 'success') item.success += 1
      if (kind === 'failed') item.failed += 1
      if (kind === 'running') item.running += 1
    })
    return Array.from(map.values()).slice(0, 8)
  }, [workflows])

  const maxTotal = Math.max(1, ...groups.map(g => g.total))
  return (
    <div className="tiny-chart">
      {groups.map(item => (
        <div className="tiny-bar-col" key={item.group}>
          <div className="tiny-bar-track">
            <div className="tiny-bar-fill" style={{ height: `${Math.max(10, (item.total / maxTotal) * 100)}%` }} />
          </div>
          <span title={item.group}>{item.group.slice(0, 5)}</span>
        </div>
      ))}
    </div>
  )
}

function browserName(userAgent) {
  const value = String(userAgent || '')
  if (/Edg\//.test(value)) return 'Edge'
  if (/Chrome\//.test(value)) return 'Chrome'
  if (/Firefox\//.test(value)) return 'Firefox'
  if (/Safari\//.test(value)) return 'Safari'
  return value ? 'Browser' : 'Unknown'
}

function PollingInfo({ clients, pollingActive, postgres, refreshSeconds, onClose }) {
  const clientCount = clients.length
  return (
    <div className="modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="polling-info-title" onMouseDown={event => event.target === event.currentTarget && onClose()}>
      <div className="vision-modal polling-info-modal">
        <div className="modal-header">
          <div>
            <span className="modal-eyebrow">Live updates</span>
            <h2 id="polling-info-title">Client polling information</h2>
            <p>{clientCount} browser client{clientCount === 1 ? '' : 's'} currently connected</p>
          </div>
          <button type="button" className="modal-close" onClick={onClose} aria-label="Close">×</button>
        </div>
        <div className="polling-client-state"><span className={`topbar-dot ${pollingActive ? 'success' : 'muted'}`} />{postgres ? `Dashboard snapshots refresh every ${refreshSeconds}s from PostgreSQL. Snowflake background polling is not required.` : pollingActive ? 'Live polling active' : 'Live polling stopped'}</div>
        {clients.length ? <div className="polling-client-list">
          {clients.map((client, index) => (
            <article className="polling-client-row" key={`${client.clientId || client.ipAddress}-${index}`}>
              <div className="polling-client-avatar">{String(client.displayName || client.userName || '?').slice(0, 1).toUpperCase()}</div>
              <div className="polling-client-identity"><strong>{client.displayName || client.userName || 'Unknown user'}</strong><span>{client.userName || 'UNKNOWN'} · {client.roleName || 'Unknown role'}</span></div>
              <dl>
                <div><dt>Page</dt><dd>{client.page || 'Unknown page'}</dd></div>
                <div><dt>IP address</dt><dd>{client.ipAddress || 'Unavailable'}</dd></div>
                <div><dt>Browser</dt><dd title={client.userAgent || ''}>{browserName(client.userAgent)}</dd></div>
                <div><dt>Connected</dt><dd>{formatDateTime(client.connectedAt)}</dd></div>
                <div><dt>Last activity</dt><dd>{formatDateTime(client.lastActivityAt)}</dd></div>
              </dl>
            </article>
          ))}
        </div> : <div className="soft-empty">No live browser clients are connected.</div>}
      </div>
    </div>
  )
}

export default function Dashboard({ onNavigate, buildInfo, realtimeState = 'connecting' }) {
  const [payload, setPayload] = useState(dashboardCache?.payload || null)
  const [health, setHealth] = useState(dashboardCache?.health || null)
  const [engineHealth, setEngineHealth] = useState(dashboardCache?.engineHealth || null)
  const fetching = useRef(false)
  const [ping, setPing] = useState(dashboardCache?.ping || null)
  const [session, setSession] = useState(dashboardCache?.session || null)
  const [activeUsers, setActiveUsers] = useState(dashboardCache?.activeUsers || [])
  const [realtime, setRealtime] = useState(dashboardCache?.realtime || null)
  const [error, setError] = useState(null)
  const [loading, setLoading] = useState(!dashboardCache)
  const [refreshing, setRefreshing] = useState(Boolean(dashboardCache))
  const [showPollingInfo, setShowPollingInfo] = useState(false)
  const [limAttention, setLimAttention] = useState(null)
  const [limAttentionError, setLimAttentionError] = useState(null)
  const [limAttentionLoading, setLimAttentionLoading] = useState(true)
  const [refreshIntervalSec, setRefreshIntervalSec] = useState(
    Number(window.sessionStorage.getItem('kumoDashboardClientRefreshSeconds') || 10)
  )

  const postgres = Boolean(health?.postgresEnginePrimary ?? buildInfo?.postgresEnginePrimary)

  async function load({ silent = false } = {}) {
    if (fetching.current) return
    fetching.current = true
    if (silent) {
      setRefreshing(true)
    } else {
      setLoading(true)
    }
    setError(null)

    try {
      const data = await api.dashboard()
      const overview = data.monitor ? dashboardOverview(data.monitor, data.engineHealth) : null
      const monitorData = overview?.error && dashboardCache?.payload
        ? { ...dashboardCache.payload, error: overview.error, engine: overview.engine } : overview || dashboardCache?.payload || null
      const healthData = data.health || dashboardCache?.health || null
      const pingData = data.ping || dashboardCache?.ping || null
      const sessionData = data.session || dashboardCache?.session || null
      const usersData = data.activeUsers?.users || dashboardCache?.activeUsers || []
      const realtimeData = data.realtime || dashboardCache?.realtime || null
      const settingsData = data.settings || dashboardCache?.settings || null

      const receivedAt = new Date().toISOString()
      dashboardCache = {
        payload: monitorData,
        health: healthData,
        engineHealth: data.engineHealth || null,
        ping: pingData,
        session: sessionData,
        activeUsers: usersData,
        realtime: realtimeData,
        settings: settingsData,
        cache: data.cache || null,
        cachedAt: receivedAt
      }

      setPayload(monitorData)
      setHealth(healthData)
      setEngineHealth(data.engineHealth || null)
      setPing(pingData)
      setSession(sessionData)
      setActiveUsers(usersData)
      setRealtime(realtimeData)
      if (data.cache?.dashboardError) setError(`Dashboard cache: ${data.cache.dashboardError}`)
    } catch (err) {
      setError(`Dashboard refresh failed: ${err.message || String(err)}. Displayed results may be stale.`)
      setHealth(previous => ({ ...previous, ok: false }))
      setEngineHealth({ ok: false, error: 'Health checks could not be refreshed', checks: {} })
      if (dashboardCache) {
        setPayload(dashboardCache.payload)
        setPing(dashboardCache.ping)
        setSession(dashboardCache.session)
        setActiveUsers(dashboardCache.activeUsers || [])
        setRealtime(dashboardCache.realtime || null)
      }
    } finally {
      fetching.current = false
      setLoading(false)
      setRefreshing(false)
    }
  }

  useEffect(() => {
    let cancelled = false
    api.session().then(sessionData => {
      if (cancelled) return
      dashboardCache = { ...(dashboardCache || {}), session: sessionData }
      setSession(sessionData)
    }).catch(err => {
      if (!cancelled && !session) setError(err.message || String(err))
    })
    return () => { cancelled = true }
  }, [])

  useEffect(() => {
    function handleRealtime(browserEvent) {
      const event = browserEvent.detail
      if (!postgres && event?.type === 'orchestration_update') {
        const monitorData = dashboardOverview(event.data)
        dashboardCache = { ...(dashboardCache || {}), payload: monitorData }
        setPayload(monitorData)
      }
      if (event?.type === 'connected') {
        load({ silent: Boolean(dashboardCache) })
      }
      if (event?.type === 'realtime_state') {
        const realtimeData = event.data || null
        const liveUsersByName = new Map()
        for (const client of realtimeData?.clients || []) {
          const key = String(client.userName || '').trim().toUpperCase()
          if (!key || key === 'UNKNOWN') continue
          const existing = liveUsersByName.get(key)
          const lastSeenAt = client.lastActivityAt || client.connectedAt
          if (!existing) {
            liveUsersByName.set(key, {
              userName: client.userName,
              displayName: client.displayName || client.userName,
              roleName: client.roleName || 'Unknown role',
              firstSeenAt: client.connectedAt,
              lastSeenAt,
              connectionCount: 1
            })
          } else {
            existing.connectionCount += 1
            if (lastSeenAt && lastSeenAt > (existing.lastSeenAt || '')) existing.lastSeenAt = lastSeenAt
            if (client.connectedAt && client.connectedAt < (existing.firstSeenAt || client.connectedAt)) existing.firstSeenAt = client.connectedAt
          }
        }
        const liveUsers = [...liveUsersByName.values()].sort((a, b) => String(b.lastSeenAt || '').localeCompare(String(a.lastSeenAt || '')))
        dashboardCache = {
          ...(dashboardCache || {}),
          realtime: realtimeData,
          activeUsers: liveUsers,
          cachedAt: new Date().toISOString()
        }
        setRealtime(realtimeData)
        setActiveUsers(liveUsers)
      }
    }
    window.addEventListener('kumo:realtime', handleRealtime)
    return () => {
      window.removeEventListener('kumo:realtime', handleRealtime)
    }
  }, [postgres])

  useEffect(() => {
    load({ silent: Boolean(dashboardCache) })
    const refresh = () => { if (document.visibilityState !== 'hidden') load({ silent: true }) }
    const id = setInterval(refresh, Math.max(5, refreshIntervalSec || 10) * 1000)
    document.addEventListener('visibilitychange', refresh)
    return () => { clearInterval(id); document.removeEventListener('visibilitychange', refresh) }
  }, [refreshIntervalSec])

  async function loadLimAttention() {
    setLimAttentionLoading(true)
    try { setLimAttention(await api.dashboardLimAttention()); setLimAttentionError(null) }
    catch (err) { setLimAttentionError(err.message || String(err)) }
    finally { setLimAttentionLoading(false) }
  }

  useEffect(() => {
    if (!buildInfo && !health) return undefined
    if (postgres) { setLimAttentionLoading(false); return undefined }
    let cancelled = false
    const loadLegacyLimAttention = () => api.dashboardLimAttention().then(result => {
      if (!cancelled) {
        setLimAttention(result)
        setLimAttentionError(null)
        setLimAttentionLoading(false)
      }
    }).catch(err => {
      if (!cancelled) {
        setLimAttentionError(err.message || String(err))
        setLimAttentionLoading(false)
      }
    })
    loadLegacyLimAttention()
    const id = window.setInterval(loadLegacyLimAttention, 30000)
    return () => { cancelled = true; window.clearInterval(id) }
  }, [postgres, Boolean(buildInfo || health)])

  function updateRefreshInterval(value) {
    const seconds = Number(value)
    setRefreshIntervalSec(seconds)
    window.sessionStorage.setItem('kumoDashboardClientRefreshSeconds', String(seconds))
  }

  const workflows = payload?.workflows || []
  const summary = payload?.summary || { total: 0, success: 0, failed: 0, running: 0, queued: 0 }
  const engine = error ? { status: 'UNKNOWN' } : payload?.engine || { status: 'UNKNOWN' }
  const unavailable = !payload || Boolean(payload.error && !workflows.length)
  const successRate = percent(summary.success, summary.resultCount)
  const successLabel = summary.resultCount ? `${successRate}%` : '—'
  const successEnd = percent(summary.success, summary.resultCount)
  const runningEnd = percent(Number(summary.success || 0) + Number(summary.warning || 0), summary.resultCount)
  const failedEnd = percent(Number(summary.success || 0) + Number(summary.warning || 0) + Number(summary.failed || 0), summary.resultCount)
  const activeCount = summary.activePlans || 0
  const failedWorkflows = workflows.filter(w => statusKind(w.lastStatus) === 'failed')
  const activeRequests = payload?.requests || []
  const recent = workflows
    .filter(workflow => workflow.lastStartTime)
    .slice()
    .sort((a, b) => String(b.lastStartTime || '').localeCompare(String(a.lastStartTime || '')))
    .slice(0, 6)

  const mockMode = Boolean(health?.mock)
  const snowflakeOk = Boolean(ping?.ok)
  const connectedClients = Number(realtime?.clientCount || 0)
  const pollingActive = Boolean(realtime?.pollingActive)
  const engineKind = engine.status === 'READY' ? 'success' : engine.status === 'DEGRADED' ? 'queued' : statusKind(engine.status)
  const checks = engineHealth?.checks || {}
  const healthTone = value => value === true ? 'success' : value === false ? 'failed' : 'muted'
  const engineOk = ['success', 'running'].includes(engineKind)

  return (
    <section className="page dashboard-page">
      <PageHeader breadcrumb="Pages / Dashboard" title="Dashboard" subtitle="Operational overview of KUMO workflows and platform health." actions={<div className="dashboard-top-actions">
          <div className="topbar-status">
            <span className={`topbar-dot ${postgres ? 'muted' : snowflakeOk ? 'success' : mockMode ? 'queued' : 'muted'}`} />
            <span title={ping?.error || ''}>{postgres ? 'Snowflake on demand' : mockMode ? 'Mock mode' : snowflakeOk ? 'Snowflake connected' : 'Snowflake not checked'}</span>
          </div>
          <button type="button" className="topbar-status realtime-status" onClick={() => setShowPollingInfo(true)} aria-label="Show client polling information">
            <span className={`topbar-dot ${realtimeState === 'connected' ? 'success' : 'muted'}`} />
            <span>{connectedClients} client{connectedClients === 1 ? '' : 's'} · {refreshIntervalSec}s refresh</span>
            <span className="realtime-info-icon" aria-hidden="true">i</span>
          </button>
          <label className="topbar-refresh-control">
            <span>Client refresh</span>
            <select value={refreshIntervalSec} onChange={event => updateRefreshInterval(event.target.value)}>
              {refreshOptions.map(seconds => <option key={seconds} value={seconds}>{seconds}s</option>)}
            </select>
          </label>
        </div>} />

      {error && <div className="alert error" role="alert">{error}</div>}
      {payload?.error && <div className="alert warning" role="alert">Workflow snapshot: {payload.error}. Last available results may be shown.</div>}
      {payload?.warming && <LoadingState>Loading workflows and jobs…</LoadingState>}
      {loading && !payload && <LoadingState>Loading dashboard…</LoadingState>}

      <div className="metric-grid vision-grid-4">
        <MetricCard
          label="Total workflows"
          value={loading || unavailable ? '—' : summary.total}
          delta={summary.resultCount ? `${successLabel} OK` : 'No completed results'}
          tone="success"
          icon="▦"
          footer={`${summary.jobs || 0} assigned jobs · ${summary.enabledJobs || 0} enabled`}
        />
        <MetricCard
          label="Active execution plans"
          value={loading || unavailable ? '—' : activeCount}
          delta={`${summary.running || 0} running`}
          tone="running"
          icon="▶"
          footer={`${summary.queued || 0} queued · ${summary.planned || 0} planned · ${summary.blocked || 0} blocked · ${summary.needsReview || 0} need review`}
        />
        <MetricCard
          label="Latest failed results"
          value={loading || unavailable ? '—' : summary.failed}
          delta={summary.failed ? 'Needs attention' : 'Clean' }
          tone={summary.failed ? 'failed' : 'success'}
          icon="!"
          footer={`${summary.failedJobs || 0} latest failed job results`}
        />
        <MetricCard
          label="Latest successful results"
          value={loading || unavailable ? '—' : summary.success}
          delta={`${successLabel} success`}
          tone="success"
          icon="✓"
          footer={`${summary.scheduled || 0} workflows with schedules enabled`}
        />
      </div>

      <div className="dashboard-layout session-layout">
        <LimAttentionCard data={limAttention} loading={limAttentionLoading} error={limAttentionError} onOpen={() => onNavigate?.('fileIngestion')} onRefresh={loadLimAttention} />

        <ActiveUsersCard users={activeUsers} currentUserName={session?.userName} />

        <div className="vision-card satisfaction-card">
          <div className="card-title-row">
            <div>
              <h3>Workflow Success Rate</h3>
              <span>Latest completed workflow results</span>
            </div>
          </div>
          <div
            className="radial-meter status-meter"
            style={{
              background: `conic-gradient(var(--green) 0 ${successEnd}%, var(--amber) ${successEnd}% ${runningEnd}%, var(--red) ${runningEnd}% ${failedEnd}%, rgba(255,255,255,0.08) ${failedEnd}% 100%)`
            }}
          >
            <div className="radial-core">
              <strong>{successLabel}</strong>
              <span>{summary.success || 0}/{summary.resultCount || 0} successful</span>
            </div>
          </div>
          <div className="status-meter-legend">
            <span className="success"><i />{summary.success || 0} OK</span>
            <span className="queued"><i />{summary.warning || 0} Warning</span>
            <span className="failed"><i />{summary.failed || 0} Failed</span>
          </div>
        </div>

        <div className="vision-card health-card">
          <div className="card-title-row">
            <div><h3>Health Checks</h3><span>PostgreSQL workflow engine and browser connection</span></div>
          </div>
          <div className="health-list">
            <HealthCheck label="Backend API" detail={health?.ok ? 'Responding' : health?.ok === false ? 'Unreachable' : 'Connecting'} tone={healthTone(health?.ok)} />
            {postgres ? <>
              <HealthCheck label="PostgreSQL" detail={checks.database === true ? 'Available' : checks.database === false ? 'Unavailable' : 'Not checked'} tone={healthTone(checks.database)} />
              <HealthCheck label="Workflow configuration" detail={checks.configuration === true && checks.schema === true ? 'Ready' : engineHealth?.error || 'Not ready'} tone={healthTone(checks.configuration === false || checks.schema === false ? false : checks.configuration && checks.schema)} />
              <HealthCheck label="Execution worker" detail={checks.worker === true ? 'Healthy · heartbeat received' : checks.worker === false ? 'Unavailable · no recent heartbeat' : 'Not checked'} tone={healthTone(checks.worker)} />
              <HealthCheck label="Scheduler" detail={checks.scheduler === true ? 'Healthy · heartbeat received' : checks.scheduler === false ? 'Unavailable · no recent heartbeat' : 'Not checked'} tone={healthTone(checks.scheduler)} />
              <HealthCheck label="Snowflake execution" detail={health?.snowflakeConfigured === false ? 'Not configured' : 'On demand · no continuous session required'} tone={health?.snowflakeConfigured === false ? 'failed' : 'muted'} />
            </> : <HealthCheck label="Snowflake session" detail={ping?.mode || health?.snowflakeConnectionMode || 'unknown'} ok={snowflakeOk || mockMode} tone={mockMode ? 'queued' : !ping ? 'muted' : undefined} />}
            <HealthCheck label="Workflow engine" detail={engine.status || 'UNKNOWN'} ok={engineOk} tone={engineKind} />
            <HealthCheck label="Browser connection" detail={`Realtime ${realtimeState} · snapshots refresh every ${refreshIntervalSec}s`} tone={realtimeState === 'connected' ? 'success' : realtimeState === 'reconnecting' || realtimeState === 'unavailable' ? 'queued' : 'muted'} />
          </div>
        </div>

      </div>

      <div className="dashboard-bottom-grid">
        <div className="vision-card chart-card">
          <div className="card-title-row">
            <div>
              <h3>Workflow Distribution</h3>
              <span>Configured workflow groups</span>
            </div>
          </div>
          <TinyBarChart workflows={workflows} />
          <div className="chart-stats">
            <div><strong>{summary.success || 0}</strong><span>Success</span></div>
            <div><strong>{summary.failed || 0}</strong><span>Failed</span></div>
            <div><strong>{summary.running || 0}</strong><span>Running</span></div>
            <div><strong>{summary.queued || 0}</strong><span>Queued</span></div>
          </div>
        </div>

        <div className="vision-card active-card">
          <div className="card-title-row">
            <div>
              <h3>Current Execution Plans</h3>
              <span>Workflow status within each active plan</span>
            </div>
          </div>
          {activeRequests.length === 0 ? (
            <div className="soft-empty">No active execution plans.</div>
          ) : activeRequests.slice(0, 8).map(request => (
            <div className="active-run" key={`${request.cascadeId || request.runId}:${request.workflowId}`}>
              <div>
                <strong>{request.workflowName}{request.mode === 'JOB_ONLY' ? ' · Job only' : ''}</strong>
                <span>Plan {(request.cascadeId || request.runId || '').slice(0, 8)} · <StatusBadge status={request.displayStatus} /></span>
              </div>
              <ProgressBar progress={{ ...request.progress, done: request.progress.finished }} status={request.status} />
            </div>
          ))}
        </div>

        <div className="vision-card activity-card">
          <div className="card-title-row">
            <div>
              <h3>Recent Activity</h3>
              <span>Latest completed workflow runs</span>
            </div>
          </div>
          <div className="activity-list">
            {recent.length ? recent.map(w => <WorkflowActivity key={`${w.workflowId}-${w.lastRunId || ''}`} workflow={w} />) : <div className="soft-empty">No recent workflow activity.</div>}
          </div>
        </div>

        <div className="vision-card risk-card">
          <div className="card-title-row">
            <div>
              <h3>Attention</h3>
              <span>Latest completed failures</span>
            </div>
          </div>
          {failedWorkflows.length === 0 ? (
            <div className="soft-empty success-text">No failed latest workflow results.</div>
          ) : failedWorkflows.slice(0, 5).map(workflow => (
            <div className="risk-row" key={workflow.workflowId}>
              <span>×</span>
              <div>
                <strong>{workflow.workflowName}</strong>
                <small>{workflow.workflowGroup || 'Ungrouped'} · {formatDateTime(workflow.lastStartTime)}</small>
              </div>
            </div>
          ))}
        </div>
      </div>
      {showPollingInfo && <PollingInfo clients={realtime?.clients || []} pollingActive={pollingActive} postgres={postgres} refreshSeconds={refreshIntervalSec} onClose={() => setShowPollingInfo(false)} />}
    </section>
  )
}
