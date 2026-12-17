import ErrorNotice from './ErrorNotice.jsx'
import { useCallback, useState } from 'react'
import { api } from '../api.js'
import EditorDialog from './EditorDialog.jsx'
import { ExecutionPlanDetails, useRead } from './ExecutionPlanDialog.jsx'
import LoadingState from './LoadingState.jsx'
import StatusBadge from './StatusBadge.jsx'
import { formatDateTimeSeconds } from '../utils/time.js'

export const planLabel = plan => `Plan ${plan.planNumber ?? plan.id?.slice(0, 8)}`

export default function PlanHistory({ workflowId, selectedId, onSelect, enabled = true }) {
  const [status, setStatus] = useState(''), [search, setSearch] = useState(''), [draftSearch, setDraftSearch] = useState('')
  const [cursors, setCursors] = useState(['']), [page, setPage] = useState(0)
  const reset = () => { setCursors(['']); setPage(0) }
  const load = useCallback(() => api.decisionPlans({ limit: 20, ...(workflowId ? { workflowId } : {}),
    ...(status ? { status } : {}), ...(search ? { search } : {}), ...(cursors[page] ? { before: cursors[page] } : {}) }), [workflowId, status, search, cursors, page])
  const history = useRead(enabled ? load : null, enabled && !page ? 5000 : 0)
  return <section className="dm-plan-history" aria-label="Plan history">
    <form className="dm-history-filters" onSubmit={event => { event.preventDefault(); setSearch(draftSearch.trim()); reset() }}>
      <label>Search plans<input type="search" value={draftSearch} placeholder="Plan number, workflow or user" maxLength={200} onChange={event => setDraftSearch(event.target.value)} /></label>
      <label>Plan status<select value={status} onChange={event => { setStatus(event.target.value); reset() }}>
        <option value="">All plans</option><option value="ACTIVE">Active plans</option>
        {['QUEUED', 'RUNNING', 'UNKNOWN', 'SUCCESS', 'WARNING', 'FAILED', 'CANCELLED', 'SKIPPED'].map(value => <option key={value} value={value}>{value}</option>)}
      </select></label>
      <button type="submit" className="button">Search</button>
      <button type="button" className="button" onClick={history.refresh}>Refresh history</button>
    </form>
    <p className="dm-help">Saved plans, newest first. Open a plan or its recorded decisions, including completed plans.</p>
    <ErrorNotice message={history.error}><button type="button" className="button" onClick={history.refresh}>Retry loading history</button></ErrorNotice>
    {history.loading && <LoadingState>Loading plan history…</LoadingState>}
    <div className="dm-overflow"><table className="dm-history-table"><thead><tr><th>Plan</th><th>Status</th><th>Requested · Stockholm</th><th>Decisions</th></tr></thead><tbody>
      {history.data?.plans.map(plan => <tr key={plan.id} className={selectedId === plan.id ? 'is-selected' : ''}>
        <th scope="row"><button type="button" className="dm-history-open" aria-label={`Open ${planLabel(plan).toLowerCase()}`} aria-pressed={selectedId === plan.id} onClick={() => onSelect(plan.id, 'plan')}>{planLabel(plan)}</button><small>{plan.name}</small></th>
        <td><StatusBadge status={plan.status} /></td><td>{formatDateTimeSeconds(plan.requestedAt)}<small>{plan.requestedBy}</small></td>
        <td><button type="button" className="dm-history-open" aria-label={`Decision history for ${planLabel(plan).toLowerCase()}`} onClick={() => onSelect(plan.id, 'history')}>Decision history</button></td>
      </tr>)}
      {history.data && !history.data.plans.length && <tr><td colSpan={4}>No saved plans match this selection.</td></tr>}
    </tbody></table></div>
    <div className="dm-pagination"><button type="button" className="button" disabled={!page || history.loading} onClick={() => setPage(value => value - 1)}>Newer plans</button><button type="button" className="button" disabled={!history.data?.nextCursor || history.loading} onClick={() => {
      setCursors(previous => [...previous.slice(0, page + 1), history.data.nextCursor]); setPage(value => value + 1)
    }}>Older plans</button></div>
  </section>
}

export function PlanHistoryDialog({ onClose }) {
  const [selected, setSelected] = useState(null)
  return <EditorDialog title="Plan history" onClose={onClose}><div className="vision-modal execution-plan-dialog">
    <div className="modal-header dm-dialog-header"><h2>Plan history</h2><button type="button" className="button" onClick={onClose} aria-label="Close plan history">Close ×</button></div>
    <div hidden={Boolean(selected)}><PlanHistory enabled={!selected} selectedId={selected?.id} onSelect={(id, tab) => setSelected({ id, tab })} /></div>
    {selected && <><button type="button" className="button" onClick={() => setSelected(null)}>← Back to plan history</button><ExecutionPlanDetails key={`${selected.id}:${selected.tab}`} planId={selected.id} initialTab={selected.tab} /></>}
  </div></EditorDialog>
}
