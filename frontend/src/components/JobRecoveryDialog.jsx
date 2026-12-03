import { useEffect, useRef, useState } from 'react'
import { api } from '../api.js'
import EditorDialog from './EditorDialog.jsx'
import WorkflowRunPlan from './WorkflowRunPlan.jsx'

export default function JobRecoveryDialog({ cascadeId, nodeId, runsEnabled = true, onClose, onAccepted }) {
  const [plan, setPlan] = useState(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [reload, setReload] = useState(0)
  const saving = useRef(false)
  useEffect(() => {
    let active = true
    setLoading(true); setPlan(null); setError('')
    api.jobRecoveryPlan(cascadeId, nodeId).then(value => { if (active) setPlan(value) })
      .catch(failure => { if (active) setError(failure.message) })
      .finally(() => { if (active) setLoading(false) })
    return () => { active = false }
  }, [cascadeId, nodeId, reload])
  async function recover(event) {
    event.preventDefault()
    if (saving.current || !plan || !runsEnabled) return
    saving.current = true; setBusy(true); setError('')
    try { onAccepted(await api.recoverWorkflowJobs(cascadeId, nodeId, plan.previewToken)) }
    catch (failure) { setError(failure.message) }
    finally { saving.current = false; setBusy(false) }
  }
  return <EditorDialog title="Recover execution plan" busy={busy} onClose={onClose}>
    <form className="vision-modal edit-form wide" onSubmit={recover}>
      <div className="modal-header"><div><h2>Recover execution plan</h2><p>Failed plan {cascadeId.slice(0, 8)}</p></div><button className="modal-close" type="button" aria-label="Close recovery preview" disabled={busy} onClick={onClose}>×</button></div>
      {error && <div className="alert error" role="alert">{error}</div>}
      {loading && <p role="status">Preparing recovery preview…</p>}
      {plan && <>
        <div className="alert info"><strong>{plan.recovery.retainedCount} successful {plan.recovery.retainedCount === 1 ? 'job retained' : 'jobs retained'} · {plan.recovery.executeCount} {plan.recovery.executeCount === 1 ? 'job to execute' : 'jobs to execute'}</strong>
          <p>Jobs rerun in the failed workflow use saved commands from configuration revision {plan.configurationRevision}. Successful jobs keep their original result and execution time. Downstream workflows keep their accepted plans.</p>
          <p>Eligible blocked descendants return to waiting. They start only when this workflow recovers and all their other dependency rules pass. Schedules remain unchanged.</p>
          <p>The original failed plan stays in History. An independent job-only run is never used as recovery evidence.</p>
        </div>
        {plan.recovery.changedCommands.length > 0 && <div className="alert info">Updated commands will be used for: {plan.recovery.changedCommands.map(job => job.name).join(', ')}.</div>}
        <WorkflowRunPlan plan={plan} />
      </>}
      {!runsEnabled && <p role="status">Execution controls are disabled.</p>}
      <div className="modal-actions"><button className="button" type="button" disabled={busy} onClick={onClose}>Cancel</button><button className="button" type="button" disabled={busy || loading} onClick={() => setReload(value => value + 1)}>Refresh preview</button><button className="button primary" type="submit" aria-label="Recover plan" disabled={busy || loading || !plan || !runsEnabled}>{busy ? 'Recovering…' : 'Recover plan'}</button></div>
    </form>
  </EditorDialog>
}
