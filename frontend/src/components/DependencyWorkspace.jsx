import { forwardRef, useCallback, useEffect, useImperativeHandle, useRef, useState } from 'react'
import DependencyCanvas from './DependencyCanvas.jsx'
import Dialog from './DependencyDialog.jsx'
import DependencyInspector from './DependencyInspector.jsx'
import './DependencyWorkspace.css'

const ALL = '__all__'
const workspace = value => ({ positions: value.positions, notes: value.notes, views: value.views || [] })

function WorksheetNameDialog({ current, views, onClose, onSave }) {
  const [name, setName] = useState(current?.name || '')
  const input = useRef(null)
  useEffect(() => { input.current?.focus() }, [])
  const trimmed = name.trim()
  const issue = !trimmed ? 'Enter a worksheet name.' : views.some(view => view.id !== current?.id && view.name.toLowerCase() === trimmed.toLowerCase()) || trimmed.toLowerCase() === 'all workflows'
    ? 'A worksheet with this name already exists.' : ''
  return <Dialog title={current ? 'Rename worksheet' : 'New worksheet'} onClose={onClose}>
    <form onSubmit={event => { event.preventDefault(); if (!issue) onSave(trimmed) }}>
      <label>Worksheet name<input ref={input} value={name} maxLength={80} onChange={event => setName(event.target.value)} /></label>
      {name && issue && <p className="od-form-error" role="alert">{issue}</p>}
      <div className="od-dialog-actions"><button className="button" type="button" onClick={onClose}>Cancel</button><button className="button primary" type="submit" disabled={Boolean(issue)}>{current ? 'Rename worksheet' : 'Create worksheet'}</button></div>
    </form>
  </Dialog>
}

function AddWorkflowsDialog({ view, workflows, onClose, onAdd }) {
  const [query, setQuery] = useState('')
  const [selected, setSelected] = useState(new Set())
  const input = useRef(null)
  useEffect(() => { input.current?.focus() }, [])
  const available = workflows.filter(row => !view.workflowIds.includes(row.workflowId))
  const filtered = available.filter(row => row.name.toLowerCase().includes(query.trim().toLowerCase())).sort((a, b) => a.name.localeCompare(b.name))
  return <Dialog title="Add workflow to this worksheet" onClose={onClose}>
    <form onSubmit={event => { event.preventDefault(); if (selected.size) onAdd([...selected]) }}>
      <label>Search workflows<input ref={input} type="search" value={query} onChange={event => setQuery(event.target.value)} /></label>
      <div className="dependency-view-picker" role="group" aria-label="Available workflows">
        {filtered.map(row => <label className="od-check" key={row.workflowId}><input type="checkbox" checked={selected.has(row.workflowId)} onChange={event => setSelected(current => {
          const next = new Set(current); if (event.target.checked) next.add(row.workflowId); else next.delete(row.workflowId); return next
        })} />{row.name}</label>)}
        {!filtered.length && <p>{available.length ? 'No matching workflows.' : 'All workflows are already in this worksheet.'}</p>}
      </div>
      <div className="od-dialog-actions"><button className="button" type="button" onClick={onClose}>Cancel</button><button className="button primary" type="submit" disabled={!selected.size}>Add selected ({selected.size})</button></div>
    </form>
  </Dialog>
}

export default forwardRef(function DependencyWorkspace({ initialLayout, onLayoutChange, disabled, rows, definitions, jobs, liveRows, source, ...props }, ref) {
  const [draft, setDraft] = useState(() => workspace(initialLayout))
  const latest = useRef(draft)
  const firstReport = useRef(true)
  const initializedAll = useRef(false)
  const [activeId, setActiveId] = useState(ALL)
  const [membershipVersion, setMembershipVersion] = useState(0)
  const [dialog, setDialog] = useState(null)
  const [selectedId, setSelectedId] = useState(null)
  const [selectedPlan, setSelectedPlan] = useState(null)
  const canvas = useRef(null)
  const viewports = useRef(new Map())
  const active = draft.views.find(view => view.id === activeId)
  const workflows = rows.filter(row => !row.jobId && row.id === row.workflowId)
  const tabs = [{ id: ALL, name: 'All workflows' }, ...draft.views]

  function update(value, first = false, baseline = null) {
    latest.current = value; setDraft(value); onLayoutChange(value, first, baseline)
  }
  useImperativeHandle(ref, () => ({ restoreLayout(value, clean = false) {
    const viewport = canvas.current?.getViewport()
    if (viewport) viewports.current.set(activeId, viewport)
    const restored = workspace(value)
    latest.current = restored; setDraft(restored); firstReport.current = clean
    initializedAll.current = true
    const restoredView = restored.views.find(view => view.id === activeId)
    if (activeId !== ALL && !restoredView) setActiveId(ALL)
    else canvas.current?.restoreLayout(restoredView || restored, clean)
    setDialog(null); setSelectedId(null)
  }, syncLayout(value) {
    // Shared edits must retain the camera, selected workflow and inspector.
    const restored = workspace(value)
    latest.current = restored; setDraft(restored); initializedAll.current = true
    const view = restored.views.find(item => item.id === activeId)
    if (activeId !== ALL && !view) { setActiveId(ALL); setSelectedId(null) }
    else canvas.current?.restoreLayout(view || restored, true)
  } }), [activeId])
  const canvasChanged = useCallback((value, _first, baseline) => {
    const current = latest.current
    if (activeId === ALL) initializedAll.current = true
    const view = current.views.find(item => item.id === activeId)
    const content = view ? { ...value, positions: Object.fromEntries(Object.entries(value.positions).filter(([id]) => view.workflowIds.includes(id))) } : value
    const next = view ? { ...current, views: current.views.map(item => item.id === view.id ? { ...item, ...content } : item) } : { ...current, ...content }
    const first = firstReport.current; firstReport.current = false
    latest.current = next; setDraft(next)
    onLayoutChange(next, first, baseline && { ...current, ...baseline })
  }, [activeId, onLayoutChange])
  function selectView(id, focus = false) {
    const viewport = canvas.current?.getViewport()
    if (viewport) viewports.current.set(activeId, viewport)
    setActiveId(id); setSelectedId(null)
    if (focus) requestAnimationFrame(() => {
      if (!document.querySelector('[role="dialog"]')) document.getElementById(`dependency-tab-${id}`)?.focus({ preventScroll: true })
    })
  }
  function inspect(id, planId = null) {
    setSelectedId(id)
    setSelectedPlan(planId ? { id: planId, request: (selectedPlan?.request || 0) + 1 } : null)
    requestAnimationFrame(() => canvas.current?.revealWorkflow(id))
  }
  function saveName(name) {
    if (dialog.type === 'rename') update({ ...draft, views: draft.views.map(view => view.id === activeId ? { ...view, name } : view) })
    else {
      const id = `view:${crypto.randomUUID()}`
      update({ ...draft, views: [...draft.views, { id, name, workflowIds: [], positions: {}, notes: [] }] })
      selectView(id, true)
    }
    setDialog(null)
  }
  function addWorkflows(ids) {
    const updated = { ...active, workflowIds: [...active.workflowIds, ...ids],
      positions: { ...active.positions, ...Object.fromEntries(ids.map(id => [id, canvas.current?.referencePosition(id) || draft.positions[id]]).filter(([, position]) => position)) } }
    update({ ...draft, views: draft.views.map(view => view.id === activeId ? updated : view) })
    canvas.current?.restoreLayout(updated)
    setMembershipVersion(current => current + 1); setDialog(null)
  }
  function removeWorkflow(row) {
    const view = latest.current.views.find(item => item.id === activeId)
    if (!view) return
    update({ ...latest.current, views: latest.current.views.map(item => item.id === activeId ? { ...item,
      workflowIds: item.workflowIds.filter(id => id !== row.workflowId), positions: Object.fromEntries(Object.entries(item.positions).filter(([id]) => id !== row.workflowId)) } : item) })
    setMembershipVersion(current => current + 1); setSelectedId(null)
  }
  const viewTabs = <div className="dependency-view-bar">
    <div role="tablist" aria-label="Dependency worksheets" className="dependency-view-tabs" onKeyDown={event => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key) || event.target.getAttribute('role') !== 'tab') return
      event.preventDefault()
      const index = tabs.findIndex(tab => tab.id === activeId)
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1 : (index + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length
      selectView(tabs[next].id, true)
    }}>
      {tabs.map(tab => <div className={`dependency-view-tab ${activeId === tab.id ? 'is-active' : ''}`} key={tab.id}>
        <button type="button" role="tab" id={`dependency-tab-${tab.id}`} aria-controls="dependency-active-view" aria-selected={activeId === tab.id} tabIndex={activeId === tab.id ? 0 : -1} disabled={disabled || Boolean(dialog)} onClick={() => selectView(tab.id, true)} onDoubleClick={() => { if (tab.id !== ALL) { selectView(tab.id); setDialog({ type: 'rename' }) } }} title={tab.name}>{tab.name}</button>
        {tab.id !== ALL && <button type="button" className="dependency-view-close" aria-label={`Delete worksheet ${tab.name}`} disabled={disabled || Boolean(dialog)} onClick={() => setDialog({ type: 'delete', view: tab })}>×</button>}
      </div>)}
    </div>
    <div className="dependency-view-controls">
      {active && <><button type="button" disabled={disabled || Boolean(dialog)} onClick={() => setDialog({ type: 'members' })}>Add workflow to this worksheet</button><button type="button" disabled={disabled || Boolean(dialog)} onClick={() => setDialog({ type: 'rename' })}>Rename worksheet</button></>}
      <button type="button" disabled={disabled || Boolean(dialog) || draft.views.length >= 100} onClick={() => setDialog({ type: 'new' })}>+ New worksheet</button>
    </div>
  </div>
  return <div className="dependency-workspace">
    <DependencyCanvas {...props} ref={canvas} key={activeId} initialLayout={active || draft} importLocal={props.importLocal && activeId === ALL && !initializedAll.current}
      onLayoutChange={canvasChanged} rows={rows} definitions={definitions} jobs={jobs} liveRows={liveRows} disabled={disabled || Boolean(dialog)}
      viewTabs={viewTabs} viewId={activeId} workflowIds={active?.workflowIds} membershipVersion={membershipVersion} onAddWorkflow={active ? () => setDialog({ type: 'members' }) : undefined}
      onRemoveWorkflow={active ? removeWorkflow : undefined} onInspect={inspect}
      initialViewport={viewports.current.get(activeId)} onViewportChange={(_event, viewport) => viewports.current.set(activeId, viewport)} />
    {selectedId && <DependencyInspector key={`${activeId}:${selectedId}:${selectedPlan?.request || 0}`} initialPlanId={selectedPlan?.id} workflowId={selectedId} rows={rows} definitions={definitions} jobs={jobs} live={liveRows?.get(selectedId)} source={source} onTabChange={() => requestAnimationFrame(() => canvas.current?.revealWorkflow(selectedId))} onClose={() => { setSelectedId(null); setSelectedPlan(null); canvas.current?.focusWorkflow(selectedId) }} />}
    {dialog && ['new', 'rename'].includes(dialog.type) && <WorksheetNameDialog current={dialog.type === 'rename' ? active : null} views={draft.views} onClose={() => setDialog(null)} onSave={saveName} />}
    {dialog?.type === 'members' && active && <AddWorkflowsDialog view={active} workflows={workflows} onClose={() => setDialog(null)} onAdd={addWorkflows} />}
    {dialog?.type === 'delete' && <Dialog title="Delete worksheet" onClose={() => setDialog(null)}>
      <p>Delete the worksheet “{dialog.view.name}” and its Notes and placements? Workflows and dependency rules are retained.</p>
      <div className="od-dialog-actions"><button type="button" className="button" onClick={() => setDialog(null)}>Cancel</button><button type="button" className="od-remove" onClick={() => {
        update({ ...draft, views: draft.views.filter(view => view.id !== dialog.view.id) }); viewports.current.delete(dialog.view.id)
        if (activeId === dialog.view.id) selectView(ALL, true)
        setDialog(null)
      }}>Delete worksheet</button></div>
    </Dialog>}
  </div>
})
