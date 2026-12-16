import { useCallback, useEffect, useId, useState } from 'react'
import { api } from '../api.js'
import EditorDialog from './EditorDialog.jsx'
import LoadingState from './LoadingState.jsx'
import StatusBadge from './StatusBadge.jsx'
import WorkflowRunPlan from './WorkflowRunPlan.jsx'
import { formatDateTimeSeconds } from '../utils/time.js'
import './ExecutionPlanDialog.css'

const title = value => String(value || '').toLowerCase().replaceAll('_', ' ').replace(/^./, c => c.toUpperCase())
const date = value => value ? formatDateTimeSeconds(value) : '—'

const activePlan = value => value.plan.active

export function useRead(load, interval, pollWhen) {
  const [data, setData] = useState(null), [error, setError] = useState(''), [loading, setLoading] = useState(true)
  const [reload, setReload] = useState(0)
  useEffect(() => {
    let active = true, fetching = false, latest = null
    setData(null); setError(''); setLoading(true)
    async function read() {
      if (!load || fetching || document.visibilityState === 'hidden') { if (!load) setLoading(false); return }
      fetching = true
      try { const result = await load(); if (active) { latest = result; setData({ load, value: result }); setError('') } }
      catch (failure) { if (active) setError(failure.message) }
      finally { fetching = false; if (active) setLoading(false) }
    }
    read()
    const timer = interval ? window.setInterval(() => { if (!pollWhen || !latest || pollWhen(latest)) read() }, interval) : null
    document.addEventListener('visibilitychange', read)
    return () => { active = false; if (timer) window.clearInterval(timer); document.removeEventListener('visibilitychange', read) }
  }, [load, interval, reload, pollWhen])
  return { data: data?.load === load ? data.value : null, error, loading, refresh: () => setReload(value => value + 1) }
}

function explanation(item, names) {
  const facts = item.facts
  if (facts.blockers?.length) return [...new Set(facts.blockers.map(blocker => `${names[blocker.nodeKey || blocker.parent] || blocker.parent || 'Plan'}: ${blocker.reason}`))].join(' · ')
  if (item.decision === 'REQUEST_ACCEPTED') return `${facts.selectedKeys?.length || 'Selected'} workflows accepted${facts.manualEntryParentsBypassed ? '; manual entry bypasses its own parent rules' : ''}`
  if (item.decision === 'NODE_ADMITTED') return 'All dependency and overlap checks passed; execution admitted.'
  if (facts.reason) return title(facts.reason)
  if (facts.state) return `${item.workflowName || 'Plan'} → ${facts.actualState || facts.state}`
  if (facts.previousState) return `Evaluation started from ${facts.previousState}`
  if (facts.errorType) return `Evaluation error: ${facts.errorType}`
  return title(item.decision)
}

function DecisionDetails({ item, names }) {
  const facts = item.facts
  return <details className="dm-decision-details"><summary>{explanation(item, names)}</summary>
    {!!facts.parentChecks?.length && <div className="dm-overflow"><table className="dm-check-table">
      <caption>Parent checks recorded at this decision</caption>
      <thead><tr>{['Parent', 'Recorded status', 'Decision', 'Parent finished', 'Workflow previous start', 'Freshness'].map(label => <th key={label}>{label}</th>)}</tr></thead>
      <tbody>{facts.parentChecks.map((check, index) => <tr key={index}>
        <th scope="row">{names[check.parent] || check.parent}{check.external && <small>Existing result from another plan</small>}</th>
        <td><StatusBadge status={check.state || 'MISSING'} showIcon={false} /></td><td>{title(check.decision)}</td>
        <td>{date(check.endedAt)}</td><td>{date(check.childLastStartedAt)}</td>
        <td>{!check.rule?.parentMustBeNewer ? 'Not required' : !check.childLastStartedAt ? 'No previous start' : !check.endedAt ? 'No completed parent result' : new Date(check.endedAt) > new Date(check.childLastStartedAt) ? 'Newer · passes' : 'Too old · fails'}
          {check.rule?.parentMustBeNewer && <small>Parent finished &gt; workflow previous start</small>}</td>
      </tr>)}</tbody>
    </table></div>}
    {!!facts.relatedChecks?.length && <ul className="dm-related-checks" aria-label="Overlap checks">{facts.relatedChecks.map((check, index) => <li key={index}>
      {names[check.nodeKey] || check.nodeKey} · Plan {String(check.cascadeId).slice(0, 8)} · {check.state} · {title(check.decision)}
    </li>)}</ul>}
    <details className="dm-recorded-facts"><summary>Recorded facts</summary><pre>{JSON.stringify(facts, null, 2)}</pre></details>
    <small>Decision #{item.id}{item.evaluationId && ` · Evaluation ${item.evaluationId}`}{item.actor && ` · ${item.actor}`}</small>
  </details>
}

export function ExecutionPlanDetails({ planId, initialTab = 'plan', onClose }) {
  const id = useId()
  const [tab, setTab] = useState(initialTab)
  const [decisionCursors, setDecisionCursors] = useState(['']), [decisionPage, setDecisionPage] = useState(0)
  const [workflow, setWorkflow] = useState(''), [live, setLive] = useState(true)
  const detailLoader = useCallback(() => api.decisionPlan(planId), [planId])
  const decisionLoader = useCallback(() => api.planDecisions(planId, { workflowKey: workflow, before: decisionCursors[decisionPage], limit: 50 }), [planId, workflow, decisionCursors, decisionPage])
  const detail = useRead(detailLoader, live ? 2000 : 0, activePlan)
  const plan = detail.data?.plan
  const decisions = useRead(tab === 'history' ? decisionLoader : null, tab === 'history' && live && plan?.active && !decisionPage ? 2000 : 0)
  const names = Object.fromEntries((plan?.nodes || []).flatMap(node => [[node.key, node.name], ...node.parents.map(parent => [parent.key, parent.name])]))
  const olderDecisions = () => { setDecisionCursors(previous => [...previous.slice(0, decisionPage + 1), decisions.data.nextCursor]); setDecisionPage(page => page + 1) }

  return <div className="execution-plan-details">
      <div className={onClose ? 'modal-header dm-dialog-header' : 'dm-dialog-header'}>
        <h2>Execution plan</h2>
        <div className="dm-dialog-actions">
          <label className="dm-live"><input type="checkbox" checked={live} onChange={event => setLive(event.target.checked)} />Live</label>
          <button className="button" type="button" onClick={() => { detail.refresh(); decisions.refresh() }}>Refresh</button>
          {onClose && <button className="button" type="button" onClick={onClose} aria-label="Close execution plan">Close ×</button>}
        </div>
      </div>
      <div className="dm-dialog-body">
        <p className="dm-plan-id" title={planId}>Plan {plan?.planNumber ?? planId}</p>
        {detail.error && <div className="alert error" role="alert">{detail.error}</div>}
        {detail.loading && <LoadingState>Loading execution plan…</LoadingState>}
        {plan && <>
          <div className="dm-plan-header"><div><h2>{plan.name} <StatusBadge status={plan.status} /></h2><p title={plan.id}>Plan {plan.planNumber ?? plan.id.slice(0, 8)} · Configuration revision {plan.configurationRevision} · {plan.trigger}</p><p>Requested {date(plan.requestedAt)} · {plan.requestedBy}{plan.endedAt && ` · Completed ${date(plan.endedAt)}`}</p></div><span className="dm-live-label">{live && plan.active ? 'Live · refreshes every 2 seconds' : 'Saved execution'}</span></div>
          {plan.manualEntryParentsBypassed && <p className="dm-notice">Manual entry: parent rules for the starting workflow were bypassed. Downstream dependency and overlap checks still apply.</p>}
          {plan.retryOf && <p className="dm-notice">Recovery of plan {plan.retryOf.cascadeId.slice(0, 8)}. Previously completed work is retained in its original plan.</p>}
          {plan.jobRecovery && <p className="dm-notice">Job recovery: {plan.jobRecovery.retainedCount} successful jobs retained from their original executions. {plan.jobRecovery.executeCount} jobs selected for execution.</p>}

          <div className="dm-tabs" role="tablist" aria-label="Plan details">
            <button type="button" id={`${id}-execution-plan-tab`} role="tab" aria-selected={tab === 'plan'} aria-controls={`${id}-execution-plan-panel`} tabIndex={tab === 'plan' ? 0 : -1} onClick={() => setTab('plan')} onKeyDown={event => { if (['ArrowRight', 'ArrowLeft'].includes(event.key)) { event.preventDefault(); setTab('history'); document.getElementById(`${id}-decision-history-tab`)?.focus() } }}>Execution plan</button>
            <button type="button" id={`${id}-decision-history-tab`} role="tab" aria-selected={tab === 'history'} aria-controls={`${id}-decision-history-panel`} tabIndex={tab === 'history' ? 0 : -1} onClick={() => setTab('history')} onKeyDown={event => { if (['ArrowRight', 'ArrowLeft'].includes(event.key)) { event.preventDefault(); setTab('plan'); document.getElementById(`${id}-execution-plan-tab`)?.focus() } }}>Decision history</button>
          </div>
          {tab === 'plan' ? <div role="tabpanel" id={`${id}-execution-plan-panel`} aria-labelledby={`${id}-execution-plan-tab`}><WorkflowRunPlan plan={plan} actual /></div>
            : <div role="tabpanel" id={`${id}-decision-history-panel`} aria-labelledby={`${id}-decision-history-tab`}>
          <section className="dm-decisions" aria-label="Decision history">
            <div className="dm-decision-toolbar"><h2>Decision history</h2><select className="status-select" aria-label="Filter decisions by workflow" value={workflow} onChange={event => { setWorkflow(event.target.value); setDecisionPage(0); setDecisionCursors(['']) }}><option value="">All workflows</option>{plan.nodes.map(node => <option key={node.key} value={node.key}>{node.name}</option>)}</select></div>
            <p className="dm-help">Newest first. Expand a decision for the recorded parent results, timestamp comparisons and overlap checks.{workflow && ' Plan-wide decisions are included.'}{decisionPage > 0 && ' Viewing an older page; select Latest decisions for live updates.'}</p>
            {decisions.error && <div className="alert error" role="alert">{decisions.error}</div>}
            {decisions.loading && <LoadingState>Loading decisions…</LoadingState>}
            <div className="dm-overflow"><table className="dm-decision-table"><thead><tr><th>Time · Stockholm</th><th>Workflow</th><th>Decision</th><th>Reason and recorded checks</th></tr></thead><tbody>
              {decisions.data?.decisions.map(item => <tr key={item.id}><td>{date(item.decidedAt)}</td><th scope="row">{item.workflowName || 'Plan'}</th><td>{title(item.decision)}<small>{item.component}</small></td><td><DecisionDetails item={item} names={names} /></td></tr>)}
              {decisions.data && !decisions.data.decisions.length && <tr><td colSpan={4} className="dm-empty">No recorded decisions for this selection.</td></tr>}
            </tbody></table></div>
            <div className="dm-pagination"><button className="button" disabled={!decisionPage} onClick={() => { setDecisionPage(0); setDecisionCursors(['']) }}>Latest decisions</button><button className="button" disabled={!decisions.data?.nextCursor || decisions.loading} onClick={olderDecisions}>Older decisions</button></div>
          </section>
            </div>}
        </>}
      </div>
  </div>
}

export default function ExecutionPlanDialog({ planId, initialTab = 'plan', onClose }) {
  return <EditorDialog title="Execution plan details" onClose={onClose}>
    <div className="vision-modal execution-plan-dialog"><ExecutionPlanDetails key={planId} planId={planId} initialTab={initialTab} onClose={onClose} /></div>
  </EditorDialog>
}
