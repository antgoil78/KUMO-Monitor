import ErrorNotice from './ErrorNotice.jsx'
import { useCallback, useEffect, useState } from 'react'
import { api } from '../api.js'
import LoadingState from './LoadingState.jsx'
import { ExecutionPlanDetails, useRead } from './ExecutionPlanDialog.jsx'
import PlanHistory, { planLabel } from './PlanHistory.jsx'
import StatusBadge from './StatusBadge.jsx'
import { formatDateTimeSeconds } from '../utils/time.js'

export default function DependencyExecutionPlans({ workflowId, source, initialPlanId = null }) {
  const [selectedId, setSelectedId] = useState(initialPlanId)
  const [historyOpen, setHistoryOpen] = useState(false), [initialTab, setInitialTab] = useState('plan')
  const load = useCallback(() => api.decisionPlans({ workflowId, limit: 10 }), [workflowId])
  const enabled = source === 'POSTGRES'
  const latest = useRead(enabled ? load : null, enabled ? 5000 : 0)
  useEffect(() => {
    if (!selectedId && latest.data?.plans.length) setSelectedId(latest.data.plans[0].id)
  }, [selectedId, latest.data])
  if (source !== 'POSTGRES') return <p className="dependency-detail-empty">Saved execution plans are available for the PostgreSQL engine.</p>
  return <section className="dependency-execution-plans" aria-label="Workflow execution plans">
    <div className="dependency-plan-list" aria-label="Execution plan list">
      <div className="dependency-plan-list-header"><h2>{historyOpen ? 'Plan history' : 'Latest 10 execution plans'}</h2>
        <button type="button" className="button dependency-history-toggle" aria-expanded={historyOpen} onClick={() => setHistoryOpen(value => !value)}>{historyOpen ? 'Latest plans' : 'Plan history'}</button>
      </div>
      {historyOpen ? <PlanHistory workflowId={workflowId} selectedId={selectedId} onSelect={(id, tab) => { setSelectedId(id); setInitialTab(tab) }} /> : <>
        <ErrorNotice message={latest.error}><button type="button" className="button" onClick={latest.refresh}>Retry loading plans</button></ErrorNotice>
        {latest.loading && <LoadingState>Loading execution plans…</LoadingState>}
        {latest.data && <table className="dependency-recent-plans"><thead><tr><th>Plan</th><th>Requested · Stockholm</th><th>Completed · Stockholm</th><th>Outcome</th></tr></thead><tbody>
          {latest.data.plans.map(plan => <tr key={plan.id} className={selectedId === plan.id ? 'is-selected' : ''} onClick={() => { setSelectedId(plan.id); setInitialTab('plan') }}>
            <th scope="row"><button type="button" aria-label={`Open ${planLabel(plan).toLowerCase()}`} aria-pressed={selectedId === plan.id}>{planLabel(plan)}</button><small>{plan.name}</small></th>
            <td>{formatDateTimeSeconds(plan.requestedAt)}</td><td>{plan.endedAt ? formatDateTimeSeconds(plan.endedAt) : '—'}</td><td><StatusBadge status={plan.status} /></td>
          </tr>)}
          {!latest.data.plans.length && <tr><td colSpan={4}>No saved execution plans for this workflow.</td></tr>}
        </tbody></table>}
      </>}
    </div>
    <aside className="dependency-plan-details" aria-label="Selected execution plan details">
      {selectedId ? <ExecutionPlanDetails key={`${selectedId}:${initialTab}`} planId={selectedId} initialTab={initialTab} /> : <p className="dependency-detail-empty">Select a plan to view its details.</p>}
    </aside>
  </section>
}
