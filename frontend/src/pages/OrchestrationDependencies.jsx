import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import LoadingState from '../components/LoadingState.jsx'
import ErrorNotice from '../components/ErrorNotice.jsx'
import { api, configurationApi } from '../api.js'
import { useConfigurationSource } from '../components/ConfigurationSource.jsx'
import DependencyWorkspace from '../components/DependencyWorkspace.jsx'
import Dialog from '../components/DependencyDialog.jsx'
import useLiveDependencies from '../utils/useLiveDependencies.js'
import useOrchestrationMonitor, { applySubmission } from '../utils/useOrchestrationMonitor.js'
import { dependencyActions } from '../utils/dependencyActions.js'
import { addWorkflowParent, dependencyCondition, dependencyConditions, dependencyRequestRows, removeWorkflowParent, validateConfiguration, workflowParentIssue } from '../utils/orchestrationDependencies.js'
import './OrchestrationMonitor.css'
import './OrchestrationDependencies.css'

const outcomeFields = ['success', 'warning', 'error']
const objectLabel = (row, rows) => row.jobId ? `${rows.find(item => item.id === row.workflowId)?.name} / ${row.name}` : row.name
function ConditionSelect({ row, rows, onChange }) {
  const condition = dependencyCondition(row)
  return <select className={condition?.port === 'success' ? 'od-accept' : condition?.port === 'failure' ? 'od-reject' : ''} aria-label={`${objectLabel(row, rows)} condition`} value={condition?.value || 'custom'} onChange={event => onChange(event.target.value)}>
    {!condition && <option value="custom" disabled>Custom (existing rules)</option>}
    {dependencyConditions.map(option => <option key={option.value} value={option.value}>{option.value}</option>)}
  </select>
}

function ConnectionDialog({ trial, workflow, rows, parentId = '', rule = null, initialRules = null, onClose, onAdd, onRemove }) {
  const hasParent = rows.some(row => row.id !== rule?.id && row.workflowId === workflow.workflowId && row.parentId)
  const [draft, setDraft] = useState(rule || { ...workflow, parentId, trigger: 'DEP', success: true, warning: false, error: false,
    parentMustBeNewer: true, sql: hasParent ? '' : workflow.sql, allow: true, ...initialRules })
  const update = (_id, field, value) => setDraft(current => ({ ...current, [field]: value }))
  const issue = draft.parentId ? workflowParentIssue(rows, workflow.workflowId, draft.parentId, rule?.id) : ''
  const parent = rows.find(row => row.id === draft.parentId)
  const otherParents = rows.filter(row => row.id !== rule?.id && row.workflowId === workflow.workflowId && row.parentId)
  return <Dialog title={`${rule ? 'Connection rules' : 'Add connection'} · ${workflow.name}`} onClose={onClose}>
    <form onSubmit={event => { event.preventDefault(); if (!issue && parent) onAdd({ ...draft, trigger: 'DEP', sql: draft.sql.trim() }) }}>
      {parent && <div className="od-relationship"><span>Parent</span><strong>{parent.name}</strong><span>→ Child</span><strong>{workflow.name}</strong></div>}
      <p className="od-help">Set the conditions for this connection. Every parent must pass its conditions before the child can run.</p>
      {otherParents.length > 0 && <div className="od-help">Other parent requirements for {workflow.name}:<ul className="od-parent-summary">{otherParents.map(row => <li key={row.id}>{rows.find(parent => parent.id === row.parentId)?.name}: {dependencyCondition(row)?.value || outcomeFields.map(field => `${field} ${row[field] === null ? 'ignored' : row[field] ? 'accepted' : 'rejected'}`).join(', ')}{row.parentMustBeNewer ? ' · Newer parent required' : ''}{row.sql ? ' · SQL condition' : ''}{!row.allow ? ' · Skip' : ''}</li>)}</ul></div>}
      <label>Condition<ConditionSelect row={draft} rows={rows} onChange={value => setDraft(current => ({ ...current, ...dependencyConditions.find(condition => condition.value === value).rules }))} /></label>
      <p className="od-help">Choose which parent outcomes allow the child to run. Unconditional accepts success, warning and error; the parent must still finish.</p>
      <label className="od-check"><input type="checkbox" checked={draft.parentMustBeNewer} onChange={event => update(draft.id, 'parentMustBeNewer', event.target.checked)} />Parent must be newer than the child's last start</label>
      <label>SQL condition<textarea rows={4} disabled={trial} value={draft.sql} onChange={event => update(draft.id, 'sql', event.target.value)} placeholder="Optional · SELECT TRUE" spellCheck={false} /></label>
      <p className="od-help">Optional SQL is checked after the parent rules pass and must return one Boolean value.</p>
      {issue && <p className="od-form-error" role="alert">{issue}</p>}
      <p className="od-help">These rules apply to this parent → child connection and save automatically when applied.</p>
      <div className="od-dialog-actions">{rule && <button className="od-remove" type="button" onClick={onRemove}>Remove connection</button>}<button className="button" type="button" onClick={onClose}>Cancel</button><button className="button primary" type="submit" disabled={!draft.parentId || Boolean(issue)}>{rule ? 'Apply rules' : 'Add connection'}</button></div>
    </form>
  </Dialog>
}

export default function OrchestrationDependencies({ onNavigate, workflowName = '', returnContext = null }) {
  const selection = useConfigurationSource()
  const { source, trial } = selection
  const configurationApiClient = configurationApi(source)
  const live = useOrchestrationMonitor(Boolean(source), source)
  const liveRows = useMemo(() => new Map((live.data?.rows || []).map(row => [String(row.WORKFLOW_ID), applySubmission(row, live.data.submissions)])), [live.data])
  const [acting, setActing] = useState(false)
  const actionPending = useRef(false)
  const runRequestIds = useRef(new Map())
  const [error, setError] = useState('')
  const [dialog, setDialog] = useState(null)
  const [message, setMessage] = useState('')
  const [notice, setNotice] = useState('')
  const [conflictReveal, setConflictReveal] = useState(0)
  useEffect(() => {
    if (!message) return
    const timer = window.setTimeout(() => setMessage(''), 5000)
    return () => window.clearTimeout(timer)
  }, [message])
  const canvas = useRef(null)
  const editor = useLiveDependencies(source, acting || Boolean(dialog))
  const { rows, setRows, catalog, revision, loading, saving, dirty, layoutChanged } = editor
  const rulesDirty = editor.rulesDirty
  const errors = useMemo(() => rows.length ? validateConfiguration(rows) : [], [rows])
  useEffect(() => {
    if (editor.layoutVersion > 0 && editor.layout) canvas.current?.syncLayout(editor.layout)
  }, [editor.layoutVersion])
  useEffect(() => {
    if (!dirty) return undefined
    const guard = event => { event.preventDefault(); event.returnValue = '' }
    const navigate = event => {
      if (!window.confirm('Some changes have not finished saving. Leave this page?')) event.preventDefault()
    }
    window.addEventListener('beforeunload', guard)
    window.addEventListener('kumo:before-navigate', navigate)
    return () => { window.removeEventListener('beforeunload', guard); window.removeEventListener('kumo:before-navigate', navigate) }
  }, [dirty])
  // Retain job assignments in the saved payload; this page edits workflow rules only.
  const workflows = useMemo(() => rows.filter(row => !row.jobId), [rows])
  function actionReasons(workflow) {
    return dependencyActions({ workflow, source, runsEnabled: live.data?.runsEnabled, busy: loading || saving || acting || Boolean(dialog),
      rulesDirty, unavailable: live.loading || Boolean(live.error), revision, monitorRevision: live.data?.configurationRevision })
  }
  async function act(workflowId, action) {
    if (actionPending.current) return
    const workflow = liveRows.get(String(workflowId))
    const reason = actionReasons(workflow)[action]
    if (reason) { setError(reason); return }
    actionPending.current = true; setActing(true); setError(''); setMessage('')
    try {
      if (action === 'state') {
        const enabled = !workflow.IS_ENABLED
        const result = trial
          ? await configurationApiClient.updateOrchestrationWorkflow(workflow.WORKFLOW_ID, { revision, enabled })
          : await api.setOrchestrationWorkflowState(workflow.WORKFLOW_ID, enabled, workflow.IS_ENABLED)
        setMessage(result.warning || `${workflow.WORKFLOW_NAME} ${enabled ? 'enabled' : 'disabled'}.`)
        await editor.refresh()
      } else if (action === 'recover') {
        const recovery = workflow.run.recovery
        if (recovery?.canRecover && recovery.runId) {
          await api.recoverTaskPrototypeRun(recovery.runId)
        } else {
          const { cascadeId, nodeId } = workflow.run.recoveryPlan
          // Keep the engine's optimistic recovery token without displaying a plan.
          const plan = await api.jobRecoveryPlan(cascadeId, nodeId)
          await api.recoverWorkflowJobs(cascadeId, nodeId, plan.previewToken)
        }
        setMessage(`${workflow.WORKFLOW_NAME} recovery queued.`)
      } else {
        const includeChildren = action === 'runDownstream', key = `${source}:${workflowId}:${action}`
        // Retrying a failed/lost response must not create another execution.
        const requestId = runRequestIds.current.get(key) || crypto.randomUUID()
        runRequestIds.current.set(key, requestId)
        const result = trial
          ? await api.startTaskPrototypeGraph(workflow.graphId, { workflowId: workflow.WORKFLOW_ID, requestId, includeChildren })
          : await api.runOrchestrationWorkflow(workflow.WORKFLOW_ID, { mode: 'WORKFLOW', jobId: null, requestId, fullRefresh: false })
        runRequestIds.current.delete(key)
        live.acceptSubmission({ ...result, workflowId: workflow.WORKFLOW_ID, requestId, mode: 'WORKFLOW', status: result.status || 'QUEUED', submittedAt: new Date().toISOString() })
        setMessage(result.warning || `${workflow.WORKFLOW_NAME} queued${includeChildren ? ' with downstream dependencies' : ''}.`)
      }
    } catch (failure) { setError(failure.message) }
    finally { actionPending.current = false; setActing(false); live.refresh() }
  }
  function workflowActions(row) {
    const workflow = liveRows.get(String(row.workflowId)), reasons = actionReasons(workflow)
    return [
      { id: 'runOnly', label: 'Run only this workflow', icon: 'play' },
      { id: 'runDownstream', label: 'Run with downstream dependencies', icon: 'dag' },
      { id: 'recover', label: 'Recover this workflow', icon: 'history' },
      { id: 'state', label: workflow?.IS_ENABLED === false ? 'Enable workflow' : 'Disable workflow', icon: workflow?.IS_ENABLED === false ? 'power' : 'pause' }
    ].map(action => ({ ...action, reason: reasons[action.id], onClick: () => act(row.workflowId, action.id) }))
  }
  const busy = loading || saving || acting || Boolean(dialog)
  const feedback = <>
    <ErrorNotice message={selection.error ? `Could not determine the configuration source: ${selection.error}` : ''}><button className="button" type="button" onClick={selection.retry}>Retry now</button></ErrorNotice>
    <ErrorNotice message={error} />
    <ErrorNotice message={editor.error ? `Changes are not saved: ${editor.error}` : editor.syncError ? `Live updates unavailable: ${editor.syncError}` : ''}><button className="button" type="button" onClick={editor.retry}>Retry</button></ErrorNotice>
    <ErrorNotice message={editor.conflicts > 0 ? `Conflicting shared changes detected. ${editor.conflictUsers?.length ? `Last shared edit by ${editor.conflictUsers.join(', ')}.` : 'The other editor’s name is unavailable.'}` : ''} reopen={conflictReveal}>
      <p>Your changes are not saved. Choose which changes to use.</p>
      <button className="button" type="button" onClick={() => editor.resolve(false)}>Use shared changes</button>
      <button className="button" type="button" onClick={() => editor.resolve(true)}>Keep my changes</button>
    </ErrorNotice>
    <ErrorNotice message={live.error ? `Live run status could not be refreshed: ${live.error}. Showing the last received status.` : ''} className="dependency-canvas-feedback"><button className="button" type="button" onClick={live.refresh}>Retry</button></ErrorNotice>
    <ErrorNotice message={notice} className="dependency-canvas-feedback" />
    {message && <div className="od-message" role="status">{message}</div>}
    <ErrorNotice message={errors.length ? `Configuration needs attention: ${errors.map(item => item.message).join(" · ")}` : ""} className="od-errors" />
  </>
  return <section className="page od-page od-canvas-page">
    <header className="od-heading"><h1>Dependency configuration</h1></header>
    <div className="dependency-surface">
    {loading && !catalog && <LoadingState>Loading workflow dependency configuration…</LoadingState>}
    <div className="dependency-canvas-notices">{feedback}</div>
    {catalog && editor.layout && <DependencyWorkspace ref={canvas} key={source} source={source} storageKey={`kumoDependencyPositions:v1:${source}`} initialLayout={editor.layout} importLocal={editor.layoutRevision === 0} onLayoutChange={layoutChanged} rows={rows} definitions={catalog.workflows} jobs={catalog.jobs} liveRows={liveRows} workflowActions={workflowActions} onWorkflowMenuOpen={source === 'POSTGRES' ? live.refresh : undefined} disabled={busy} initialQuery={workflowName} onNotice={setNotice}
      historyAction={<button className="button" type="button" disabled={busy} onClick={() => setDialog({ type: 'history' })}>Configuration history</button>}
      actions={<>
        <span className={`dependency-save-status${editor.error || editor.syncError || editor.conflicts ? ' is-error' : ''}`} role="status" aria-live="polite">{editor.conflicts ? <button className="dependency-conflict-open" type="button" onClick={() => setConflictReveal(value => value + 1)}>Resolve conflict</button> : editor.error ? 'Not saved' : saving ? 'Saving…' : dirty ? 'Changes pending…' : editor.syncError ? 'Reconnecting…' : 'Live · All changes saved'}</span>
        <button className="button" type="button" disabled={busy || !editor.canUndo || editor.conflicts > 0} onClick={editor.undo} aria-label="Undo" title="Undo your last change">↶ Undo</button>
        {returnContext && <button className="button" type="button" disabled={busy || dirty} onClick={() => onNavigate('orchestrationMonitor', returnContext)}>← Monitor</button>}
      </>}
      onAdd={(workflow, parentId, initialRules) => setDialog({ type: 'connection', workflow, parentId, initialRules })}
      onEdit={rule => setDialog({ type: 'connection', workflow: workflows.find(row => row.id === rule.workflowId), rule })} />}
    </div>
    {dialog?.type === 'connection' && <ConnectionDialog trial={trial} workflow={dialog.workflow} rows={workflows} parentId={dialog.parentId} rule={dialog.rule} initialRules={dialog.initialRules} onClose={() => setDialog(null)}
      onRemove={() => { setRows(current => removeWorkflowParent(current, dialog.rule.id)); setMessage(''); setDialog(null) }}
      onAdd={values => { setRows(current => dialog.rule ? current.map(row => row.id === dialog.rule.id ? values : row) : addWorkflowParent(current, dialog.workflow.workflowId, values)); setMessage(''); setDialog(null) }} />}
    {dialog?.type === 'history' && <Dialog title="Configuration history" onClose={() => setDialog(null)}>
      {catalog.revisions?.length > 0 ? <ol className="od-history">{catalog.revisions.map(item => <li key={item.revision}><strong>Revision {item.revision}</strong><span>{item.changed_by}</span><time dateTime={item.changed_at}>{new Date(item.changed_at).toLocaleString()}</time></li>)}</ol> : <p className="od-help">No configuration history is available{revision ? ` for revision ${revision}` : ''}.</p>}
    </Dialog>}
  </section>
}
