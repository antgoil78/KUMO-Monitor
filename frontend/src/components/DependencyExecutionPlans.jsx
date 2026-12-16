import { useCallback, useEffect, useState } from 'react'
import { api } from '../api.js'
import LoadingState from './LoadingState.jsx'
import { ExecutionPlanDetails, useRead } from './ExecutionPlanDialog.jsx'
import PlanHistory from './PlanHistory.jsx'

export default function DependencyExecutionPlans({ workflowId, source, initialPlanId = null }) {
  const [selectedId, setSelectedId] = useState(initialPlanId)
  const [historyOpen, setHistoryOpen] = useState(false), [initialTab, setInitialTab] = useState('plan')
  const load = useCallback(() => api.decisionPlans({ workflowId, limit: 1 }), [workflowId])
  const needsLatest = source === 'POSTGRES' && !selectedId
  const latest = useRead(needsLatest ? load : null, needsLatest ? 5000 : 0)
  useEffect(() => {
    if (!selectedId && latest.data?.plans.length) setSelectedId(latest.data.plans[0].id)
  }, [selectedId, latest.data])
  if (source !== 'POSTGRES') return <p className="dependency-detail-empty">Saved execution plans are available for the PostgreSQL engine.</p>
  return <section className="dependency-execution-plans" aria-label="Workflow execution plans">
    <div className="dependency-plan-details">
      <button type="button" className="button dependency-history-toggle" aria-expanded={historyOpen} onClick={() => setHistoryOpen(value => !value)}>Plan history</button>
      <div hidden={!historyOpen}><PlanHistory enabled={historyOpen} workflowId={workflowId} selectedId={selectedId} onSelect={(id, tab) => { setSelectedId(id); setInitialTab(tab); setHistoryOpen(false) }} /></div>
      {selectedId ? <ExecutionPlanDetails key={`${selectedId}:${initialTab}`} planId={selectedId} initialTab={initialTab} /> : <>
        {latest.error && <div className="alert error" role="alert">{latest.error} <button type="button" className="button" onClick={latest.refresh}>Retry loading plan</button></div>}
        {latest.loading && <LoadingState>Loading execution plan…</LoadingState>}
        {latest.data && !latest.data.plans.length && <p className="dependency-detail-empty">No saved execution plans for this workflow.</p>}
      </>}
    </div>
  </section>
}
