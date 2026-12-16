import { forwardRef, useEffect, useId, useImperativeHandle, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { Background, BackgroundVariant, BaseEdge, ConnectionLineType, Controls, MarkerType, MiniMap, ReactFlow, useNodesState, useStoreApi } from '@xyflow/react'
import dagre from '@dagrejs/dagre'
import DependencyWorkflowNode from './DependencyWorkflowNode.jsx'
import { dependencyNodeHandles, dependencyNodeSize, dependencyWorkflowStatus, worksheetReferences, worksheetReferencePositions, workflowTechnologies } from '../utils/dependencyWorkflow.js'
import ActionIcon from './ActionIcon.jsx'
import DependencyNote, { NoteDialog, noteNode, readNotes, serializeNotes } from './DependencyNote.jsx'
import { dependencyCondition, dependencyConditions, workflowParentIssue } from '../utils/orchestrationDependencies.js'
import { dependencyScope } from '../utils/workflowDag.js'
import { connectionPlans, workflowPlans } from '../utils/dependencyPlans.js'
import '../pages/WorkflowFlow.css'
import './DependencyCanvas.css'

const nodeTypes = { workflow: DependencyWorkflowNode, reference: DependencyWorkflowNode, note: DependencyNote }

function ConnectionCancellation({ canvas, disabled, onCancel }) {
  const store = useStoreApi()
  useEffect(() => {
    function cancel() {
      if (!store.getState().connectionClickStartHandle) return
      // React Flow keeps click-to-connect state separately from drag state.
      // Clear both so output handles become available for the next attempt.
      store.setState({ connectionClickStartHandle: null })
      store.getState().cancelConnection()
      onCancel(null)
    }
    function pointerDown(event) {
      const handle = event.target.closest?.('.react-flow__handle')
      if (event.button !== 0 || !handle || !canvas.current?.contains(handle)) cancel()
    }
    function keyDown(event) { if (event.key === 'Escape') cancel() }
    if (disabled) cancel()
    document.addEventListener('pointerdown', pointerDown, true)
    document.addEventListener('keydown', keyDown)
    return () => {
      document.removeEventListener('pointerdown', pointerDown, true)
      document.removeEventListener('keydown', keyDown)
    }
  }, [canvas, disabled, onCancel, store])
  return null
}
function DependencyEdge({ id, sourceX, sourceY, targetX, targetY, style, markerEnd, interactionWidth }) {
  const midX = (sourceX + targetX) / 2, midY = (sourceY + targetY) / 2
  // A vertex halfway along the straight path anchors the direction arrow there.
  return <BaseEdge id={id} path={`M ${sourceX} ${sourceY} L ${midX} ${midY} L ${targetX} ${targetY}`} style={style} markerMid={markerEnd} interactionWidth={interactionWidth} />
}
const edgeTypes = { straight: DependencyEdge }
const outcomePorts = [
  { port: 'success', label: 'Success', color: '#6abe9e', rules: dependencyConditions.find(condition => condition.value === 'OnSuccess').rules },
  { port: 'unconditional', label: 'Unconditional', color: '#9a9ca5', lineColor: '#9a9ca5', rules: dependencyConditions.find(condition => condition.value === 'Unconditional').rules },
  { port: 'failure', label: 'Error', color: '#cd5362', rules: dependencyConditions.find(condition => condition.value === 'OnError').rules }
]

function rulePort(row) {
  const condition = dependencyCondition(row)
  return condition ? { ...outcomePorts.find(port => port.port === condition.port), label: condition.value } : { ...outcomePorts[1], label: 'Custom rules' }
}
const horizontalGap = 100, verticalGap = 70

function layoutNodes(workflows, rules, technologies) {
  const graph = new dagre.graphlib.Graph().setDefaultEdgeLabel(() => ({}))
  graph.setGraph({ rankdir: 'LR', ranksep: horizontalGap, nodesep: verticalGap, marginx: 30, marginy: 30 })
  workflows.forEach(row => graph.setNode(row.workflowId, dependencyNodeSize(technologies.get(row.workflowId))))
  const ids = new Set(workflows.map(row => row.workflowId))
  rules.filter(row => ids.has(row.parentId) && ids.has(row.workflowId))
    .forEach(row => graph.setEdge(row.parentId, row.workflowId))
  dagre.layout(graph)
  return workflows.map(row => {
    const position = graph.node(row.workflowId)
    const { width, height } = dependencyNodeSize(technologies.get(row.workflowId))
    return { id: row.workflowId, type: 'workflow', position: { x: position.x - width / 2, y: position.y - height / 2 },
      width, height, style: { width, height }, handles: dependencyNodeHandles(technologies.get(row.workflowId)) }
  })
}

function ruleLabel(row) {
  const statuses = ['success', 'warning', 'error'].map(field => `${field}: ${row[field] === null ? 'ignore' : row[field] ? 'accept' : 'reject'}`)
  return `${row.allow ? 'Allow' : 'Skip'} · ${statuses.join(' · ')}${row.parentMustBeNewer ? ' · Newer parent' : ' · Parent freshness not required'}${row.sql ? ' · SQL' : ''}`
}

function readPositions(storageKey) {
  try {
    const stored = JSON.parse(window.localStorage.getItem(storageKey))
    if (!stored || typeof stored !== 'object' || Array.isArray(stored)) return new Map()
    return new Map(Object.entries(stored).filter(([, position]) => position && Number.isFinite(position.x) && Number.isFinite(position.y))
      .map(([id, { x, y }]) => [id, { x, y }]))
  } catch { return new Map() }
}

export default forwardRef(function DependencyCanvas({ rows, definitions, jobs, liveRows, workflowActions, disabled: externalDisabled, storageKey, initialLayout, importLocal, onLayoutChange, initialQuery = '', historyAction, actions, feedback, onAdd, onEdit,
  viewTabs, viewId, workflowIds, membershipVersion, onAddWorkflow, onRemoveWorkflow, onInspect, onWorkflowMenuOpen, initialViewport, onViewportChange }, ref) {
  const [savedPositions] = useState(() => importLocal ? readPositions(storageKey) : new Map(Object.entries(initialLayout.positions)))
  const [savedNotes] = useState(() => importLocal ? readNotes(`${storageKey}:notes`) : initialLayout.notes.map(noteNode))
  const [query, setQuery] = useState(initialQuery)
  const [searchOpen, setSearchOpen] = useState(false)
  const [activeResult, setActiveResult] = useState(-1)
  const [scopeId, setScopeId] = useState(null)
  const [viewMenu, setViewMenu] = useState(null)
  const [noteDialog, setNoteDialog] = useState(null)
  const [panningNoteId, setPanningNoteId] = useState(null)
  const disabled = externalDisabled || Boolean(noteDialog)
  const [connectionSource, setConnectionSource] = useState(null)
  const [notice, setNotice] = useState('')
  const [selectedPlan, setSelectedPlan] = useState(null)
  const [previewPlan, setPreviewPlan] = useState(null)
  const workflows = useMemo(() => rows.filter(row => !row.jobId && row.id === row.workflowId), [rows])
  const rules = useMemo(() => rows.filter(row => !row.jobId && row.parentId), [rows])
  const technologies = useMemo(() => workflowTechnologies(rows, jobs), [rows, jobs])
  const layout = useMemo(() => layoutNodes(workflows, rules, technologies), [workflows, rules, technologies])
  const [nodes, setNodes, onNodesChange] = useNodesState([...savedNotes, ...layout.map(node => ({ ...node, position: savedPositions.get(node.id) || node.position }))])
  const instance = useRef(null)
  const canvas = useRef(null)
  const rightPress = useRef(null)
  const firstLayout = useRef(true)
  const [layoutEpoch, setLayoutEpoch] = useState(0)
  const imported = useRef(importLocal && (savedPositions.size > 0 || savedNotes.length > 0))
  const search = useRef(null)
  const searchInput = useRef(null)
  const viewOptions = useRef(null)
  const resultListId = useId()
  useImperativeHandle(ref, () => ({
    getViewport: () => instance.current?.getViewport(),
    referencePosition(id) {
      const node = instance.current?.getNode(id)
      return node?.type === 'reference' ? node.position : null
    },
    focusWorkflow: id => canvas.current?.querySelector(`.react-flow__node[data-id="${CSS.escape(id)}"]`)?.focus({ preventScroll: true }),
    revealWorkflow(id) {
      const flow = instance.current, element = canvas.current
      const node = flow?.getNode(id)
      if (!node || !element) return
      const viewport = flow.getViewport(), { zoom } = viewport
      const left = node.position.x * zoom + viewport.x, top = node.position.y * zoom + viewport.y
      const width = node.style.width * zoom, height = node.style.height * zoom
      const dx = left < 24 ? 24 - left : left + width > element.clientWidth - 24 ? element.clientWidth - 24 - left - width : 0
      const dy = top < 24 ? 24 - top : top + height > element.clientHeight - 24 ? element.clientHeight - 24 - top - height : 0
      if (dx || dy) flow.setViewport({ ...viewport, x: viewport.x + dx, y: viewport.y + dy })
    },
    restoreLayout(value, clean = false) {
      if (clean) { firstLayout.current = true; imported.current = false; setLayoutEpoch(value => value + 1) }
      setNodes(current => [...value.notes.map(noteNode), ...layout.map(node => ({ ...current.find(item => item.id === node.id), ...node,
        position: value.positions[node.id] || node.position }))])
    }
  }), [layout, setNodes])
  useEffect(() => {
    // Connection changes redraw the edges while retaining object positions and the viewport.
    setNodes(current => [...current.filter(node => node.type === 'note'), ...layout.map(node => ({ ...current.find(item => item.id === node.id), ...node, position: current.find(item => item.id === node.id)?.position || savedPositions.get(node.id) || node.position }))])
  }, [layout, savedPositions, setNodes])
  const workflowNodes = nodes.filter(node => node.type === 'workflow')
  const positions = JSON.stringify(Object.fromEntries(workflowNodes.map(node => [node.id, node.position])))
  const noteSnapshot = serializeNotes(nodes)
  const dragging = nodes.some(node => node.dragging || node.resizing)
  useEffect(() => {
    // Keep visual edits in the page draft until the shared Save changes action.
    if (dragging) return
    const first = firstLayout.current
    firstLayout.current = false
    const baseline = first && imported.current ? { positions: Object.fromEntries(layout.map(node => [node.id, node.position])), notes: [] } : null
    onLayoutChange({ positions: JSON.parse(positions), notes: JSON.parse(noteSnapshot) }, first, baseline)
  }, [positions, noteSnapshot, dragging, layoutEpoch, onLayoutChange])

  const members = useMemo(() => new Set(workflowIds || workflows.map(row => row.workflowId)), [workflowIds, workflows])
  const plansByWorkflow = useMemo(() => new Map(workflows.map(row => [row.workflowId, workflowPlans(liveRows?.get(row.workflowId))])), [workflows, liveRows])
  const activePlans = useMemo(() => {
    const plans = new Map()
    for (const [workflowId, entries] of plansByWorkflow) {
      if (!members.has(workflowId)) continue
      for (const plan of entries) {
        if (!plans.has(plan.cascadeId)) plans.set(plan.cascadeId, { ...plan, workflowId, workflowCount: 0 })
        plans.get(plan.cascadeId).workflowCount++
      }
    }
    return [...plans.values()].sort((a, b) => a.planNumber - b.planNumber)
  }, [plansByWorkflow, members])
  const highlightedPlan = [previewPlan, selectedPlan].find(id => activePlans.some(plan => plan.cascadeId === id)) || null
  useEffect(() => {
    if (selectedPlan && !activePlans.some(plan => plan.cascadeId === selectedPlan)) setSelectedPlan(null)
  }, [activePlans, selectedPlan])
  const results = useMemo(() => workflows.filter(row => members.has(row.workflowId) && row.name.toLowerCase().includes(query.trim().toLowerCase()))
    .sort((a, b) => a.name.localeCompare(b.name)), [workflows, query, members])
  const matches = useMemo(() => {
    const connected = scopeId ? dependencyScope(rules.map(row => ({ PARENT_WORKFLOW_ID: row.parentId, CHILD_WORKFLOW_ID: row.workflowId })), [scopeId]) : members
    return new Set(workflows.filter(row => members.has(row.workflowId) && connected.has(row.workflowId)).map(row => row.workflowId))
  }, [scopeId, rules, workflows, members])
  const knownIds = useMemo(() => new Set(workflows.map(row => row.workflowId)), [workflows])
  const referenceIds = useMemo(() => workflowIds ? worksheetReferences(rules, members, matches, knownIds) : new Set(), [workflowIds, rules, members, matches, knownIds])
  const visibleIds = new Set([...matches, ...referenceIds])
  const referencePositions = worksheetReferencePositions(workflowNodes, rules, matches, referenceIds)
  const firstMembership = useRef(true)
  useEffect(() => {
    if (firstMembership.current) { firstMembership.current = false; return }
    setScopeId(null)
    requestAnimationFrame(() => instance.current?.fitView({ padding: 0.15 }))
  }, [membershipVersion])
  useEffect(() => {
    if (!searchOpen) return undefined
    function outside(event) { if (!search.current?.contains(event.target)) setSearchOpen(false) }
    document.addEventListener('pointerdown', outside)
    return () => document.removeEventListener('pointerdown', outside)
  }, [searchOpen])
  useEffect(() => { if (disabled) { setSearchOpen(false); setViewMenu(null) } }, [disabled])
  useEffect(() => {
    const clear = () => { rightPress.current = null }
    window.addEventListener('pointerup', clear)
    window.addEventListener('pointercancel', clear)
    window.addEventListener('blur', clear)
    return () => {
      window.removeEventListener('pointerup', clear)
      window.removeEventListener('pointercancel', clear)
      window.removeEventListener('blur', clear)
    }
  }, [])
  useEffect(() => {
    if (!panningNoteId) return
    const finish = () => setPanningNoteId(null)
    window.addEventListener('pointerup', finish)
    window.addEventListener('pointercancel', finish)
    window.addEventListener('blur', finish)
    return () => {
      window.removeEventListener('pointerup', finish)
      window.removeEventListener('pointercancel', finish)
      window.removeEventListener('blur', finish)
    }
  }, [panningNoteId])
  useLayoutEffect(() => {
    if (!viewMenu) return
    const element = viewOptions.current
    element.style.top = `${Math.max(8, Math.min(viewMenu.y, window.innerHeight - element.getBoundingClientRect().height - 8))}px`
    element.querySelector('button:not(:disabled)')?.focus({ preventScroll: true })
  }, [viewMenu])
  useEffect(() => {
    if (!viewMenu) return undefined
    function dismiss(event) {
      if (!viewOptions.current?.contains(event.target)) setViewMenu(null)
    }
    function keydown(event) {
      if (event.key === 'Escape') {
        event.preventDefault(); setViewMenu(null); viewMenu.trigger?.focus({ preventScroll: true })
      }
    }
    function close(event) {
      if (event.type !== 'scroll' || !viewOptions.current?.contains(event.target)) setViewMenu(null)
    }
    document.addEventListener('pointerdown', dismiss)
    document.addEventListener('keydown', keydown)
    window.addEventListener('resize', close)
    window.addEventListener('scroll', close, true)
    return () => {
      document.removeEventListener('pointerdown', dismiss)
      document.removeEventListener('keydown', keydown)
      window.removeEventListener('resize', close)
      window.removeEventListener('scroll', close, true)
    }
  }, [viewMenu])
  useEffect(() => {
    if (searchOpen && activeResult >= 0) document.getElementById(`${resultListId}-${activeResult}`)?.scrollIntoView({ block: 'nearest' })
  }, [activeResult, searchOpen, resultListId])

  function chooseResult(workflow) {
    searchInput.current?.focus()
    setQuery(workflow.name); setSearchOpen(false); setActiveResult(-1); setScopeId(null); setNotice('')
    setNodes(current => current.map(node => ({ ...node, selected: node.id === workflow.workflowId })))
    onInspect?.(workflow.workflowId)
    const node = nodes.find(node => node.id === workflow.workflowId)
    if (node) requestAnimationFrame(() => {
      const flow = instance.current, element = canvas.current
      if (!flow || !element) return
      // The inspector changes the available height in this same render. Use
      // the actual canvas size rather than React Flow's previous measurement.
      const zoom = flow.getZoom()
      flow.setViewport({ x: element.clientWidth / 2 - (node.position.x + node.style.width / 2) * zoom,
        y: element.clientHeight / 2 - (node.position.y + node.style.height / 2) * zoom, zoom })
    })
  }
  function searchKey(event) {
    if (['ArrowDown', 'ArrowUp'].includes(event.key)) {
      event.preventDefault(); setSearchOpen(true)
      setActiveResult(current => results.length ? (event.key === 'ArrowDown' ? current + 1 : current < 0 ? results.length - 1 : current - 1 + results.length) % results.length : -1)
    } else if (event.key === 'Enter' && searchOpen && results.length) {
      event.preventDefault(); chooseResult(results[activeResult < 0 ? 0 : activeResult])
    } else if (event.key === 'Escape') {
      event.preventDefault(); setSearchOpen(false); setActiveResult(-1)
    } else if (event.key === 'Tab') setSearchOpen(false)
  }
  function openViewOptions(event, node = null) {
    event.preventDefault(); event.stopPropagation()
    if (disabled || node?.type === 'reference') return
    setSearchOpen(false)
    const workflow = node ? workflows.find(row => row.workflowId === node.id) : null
    if (workflow) {
      setNodes(current => current.map(item => ({ ...item, selected: item.id === node.id })))
      onInspect?.(node.id)
      onWorkflowMenuOpen?.()
    }
    setViewMenu({ workflow, note: node?.type === 'note' ? nodes.find(item => item.id === node.id) : null,
      x: event.clientX, y: event.clientY, trigger: event.target.closest('.react-flow__node') || searchInput.current })
  }
  function openNoteEditor(note = null) {
    if (disabled) return
    const trigger = note ? canvas.current.querySelector(`[data-id="${CSS.escape(note.id)}"]`) : searchInput.current
    trigger?.focus({ preventScroll: true })
    setViewMenu(null); setNoteDialog({ note })
  }
  function removeNote(id) {
    if (disabled) return
    setViewMenu(null)
    setNodes(current => current.filter(node => node.id !== id || node.type !== 'note'))
    searchInput.current?.focus({ preventScroll: true })
  }
  function addNote(values) {
    if (!instance.current) return
    const flow = instance.current, box = canvas.current.getBoundingClientRect()
    const center = flow.screenToFlowPosition({ x: box.x + box.width / 2, y: box.y + box.height / 2 })
    const topLeft = flow.screenToFlowPosition({ x: box.x + 24, y: box.y + 24 })
    const bottomRight = flow.screenToFlowPosition({ x: box.right - 24, y: box.bottom - 24 })
    let noteWidth = Math.max(240, Math.min(600, bottomRight.x - topLeft.x)), noteHeight = Math.max(160, Math.min(380, bottomRight.y - topLeft.y))
    let position = { x: Math.max(topLeft.x, Math.min(center.x - noteWidth / 2, bottomRight.x - noteWidth)),
      y: Math.max(topLeft.y, Math.min(center.y - noteHeight / 2, bottomRight.y - noteHeight)) }
    const visible = workflowNodes.filter(node => matches.has(node.id))
    if (visible.length) {
      position = { x: Math.min(...visible.map(node => node.position.x)) - 48, y: Math.min(...visible.map(node => node.position.y)) - 190 }
      noteWidth = Math.max(...visible.map(node => node.position.x + node.style.width)) + 48 - position.x
      noteHeight = Math.max(...visible.map(node => node.position.y + node.style.height)) + 48 - position.y
    }
    const note = noteNode({ id: `note:${crypto.randomUUID()}`, width: noteWidth, height: noteHeight,
      position, ...values })
    note.selected = true
    setViewMenu(null); setSearchOpen(false)
    setNodes(current => [note, ...current.map(node => ({ ...node, selected: false }))])
    if (visible.length) requestAnimationFrame(() => flow.fitView({ padding: 0.15 }))
  }
  function applyView() {
    const { workflow, trigger } = viewMenu
    setViewMenu(null); trigger?.focus({ preventScroll: true })
    setScopeId(workflow?.workflowId || null); setQuery(''); setSearchOpen(false); setActiveResult(-1); setNotice('')
    setNodes(current => current.map(item => ({ ...item, selected: item.id === workflow?.workflowId })))
    const visible = workflow ? new Set([...dependencyScope(rules.map(row => ({ PARENT_WORKFLOW_ID: row.parentId, CHILD_WORKFLOW_ID: row.workflowId })), [workflow.workflowId])].filter(id => members.has(id))) : members
    const context = workflowIds ? worksheetReferences(rules, members, visible, knownIds) : []
    requestAnimationFrame(() => instance.current?.fitView({ nodes: [...visible, ...context].map(id => ({ id })), includeHiddenNodes: true, padding: 0.15 }))
  }
  const displayedNodes = nodes.map(node => {
    // Let background gestures reach React Flow's canvas pan handler. Only a
    // left drag on the heading or resize control should manipulate the note.
    if (node.type === 'note') return { ...node, draggable: !disabled && panningNoteId !== node.id, connectable: false, zIndex: node.selected ? 2 : 1, ariaLabel: `Note: ${node.data.text || 'Untitled'}`,
      data: { ...node.data, disabled,
        onEdit: () => openNoteEditor(node),
        onRemove: () => removeNote(node.id) } }
    const workflow = workflows.find(row => row.workflowId === node.id)
    const definition = definitions?.find(row => String(row.WORKFLOW_ID) === node.id)
    const input = { port: 'input', color: '#6b7b90' }
    const reference = referenceIds.has(node.id)
    const plans = plansByWorkflow.get(node.id) || []
    const faded = highlightedPlan && !plans.some(plan => plan.cascadeId === highlightedPlan)
    return { ...node, type: reference ? 'reference' : 'workflow', position: referencePositions.get(node.id) || node.position,
      style: { ...node.style, opacity: faded ? 0.25 : undefined },
      hidden: !visibleIds.has(node.id), draggable: !disabled && !reference, selectable: !reference, focusable: !reference, connectable: !disabled && !reference,
      selected: !reference && node.selected, zIndex: node.selected && !reference ? 12 : 11,
      ariaLabel: reference ? `${workflow.name}: External dependency, read-only` : undefined,
      domAttributes: { 'aria-disabled': reference || undefined, onDoubleClick: reference ? event => event.stopPropagation() : undefined,
        onKeyDownCapture: event => { if (!reference && event.target === event.currentTarget && ['Enter', ' '].includes(event.key)) onInspect?.(node.id) } },
      data: { label: workflow.name, description: definition?.WORKFLOW_GROUP || 'Dependency configuration', tone: 'neutral',
        technologies: technologies.get(node.id) || [], status: dependencyWorkflowStatus(liveRows?.get(node.id)), enabled: definition?.IS_ENABLED ?? liveRows?.get(node.id)?.IS_ENABLED,
        plans, onPreviewPlan: setPreviewPlan,
        onOpenPlan: reference ? undefined : planId => { setSelectedPlan(planId); onInspect?.(node.id, planId) },
        dependencyEditor: true, parentCount: rules.filter(row => row.workflowId === node.id).length,
        jobCount: rows.filter(row => row.jobId && row.workflowId === node.id).length,
        inputs: [input], outputs: outcomePorts, isRelationshipRelated: true, isRelationshipFocus: !reference && Boolean(node.selected), reference, disabled: disabled || reference } }
  })
  const edges = rules.map(row => {
    const port = rulePort(row), color = port.lineColor || port.color
    const reference = referenceIds.has(row.parentId) || referenceIds.has(row.workflowId)
    const visible = visibleIds.has(row.parentId) && visibleIds.has(row.workflowId) && (matches.has(row.parentId) || matches.has(row.workflowId))
    const plans = reference ? [] : connectionPlans(plansByWorkflow.get(row.parentId) || [], plansByWorkflow.get(row.workflowId) || [])
    const faded = highlightedPlan && !plans.some(plan => plan.cascadeId === highlightedPlan)
    return { id: row.id, source: row.parentId, target: row.workflowId, sourceHandle: `out-${port.port}`, targetHandle: 'in-input',
      hidden: !visible, type: 'straight', zIndex: 10, selectable: !reference, focusable: !reference,
      data: { reference }, className: reference ? 'dependency-reference-edge' : undefined,
      ariaLabel: `${workflows.find(item => item.id === row.parentId)?.name || 'Unknown parent'} → ${row.name}: ${ruleLabel(row)}. ${reference ? 'External dependency, read-only.' : 'Click to edit.'}`,
      domAttributes: { onKeyDown: event => { if (!disabled && !reference && ['Enter', ' '].includes(event.key)) { event.preventDefault(); onEdit(row) } } },
      style: { stroke: color, strokeWidth: reference ? 3 : 4, opacity: faded ? 0.12 : reference ? 0.55 : 1, strokeDasharray: reference || !row.allow || !row.parentMustBeNewer ? '6 4' : undefined }, markerEnd: { type: MarkerType.ArrowClosed, color } }
  })
  function connect(connection) {
    if (disabled || !members.has(connection.source) || !members.has(connection.target)) return
    const port = outcomePorts.find(port => `out-${port.port}` === connection.sourceHandle)
    if (!port) return
    const issue = workflowParentIssue(rows, connection.target, connection.source)
    if (issue) { setNotice(issue); return }
    const child = workflows.find(row => row.id === connection.target)
    setNotice('')
    onAdd(child, connection.source, port.rules)
  }
  function startConnection(_event, { nodeId, handleId }) {
    setNotice('')
    if (!members.has(nodeId)) return
    const port = outcomePorts.find(port => `out-${port.port}` === handleId)
    setConnectionSource(port ? { nodeId, port } : null)
  }
  function endConnection(event, state) {
    setConnectionSource(null)
    if (state.isValid || disabled || state.fromHandle?.type !== 'source') return
    // Also accept dropping the line on the child's card, away from its input dot.
    const pointer = event.changedTouches?.[0] || event
    const element = document.elementFromPoint(pointer.clientX, pointer.clientY)
    const target = element?.closest('.react-flow__node-workflow')?.dataset.id
    if (target) connect({ source: state.fromNode.id, sourceHandle: state.fromHandle.id, target })
  }
  return <div className="dependency-canvas-editor">
    <div className="dependency-toolbar" role="toolbar" aria-label="Dependency configuration actions">
      <div className="dependency-search" ref={search} onBlur={event => { if (!event.currentTarget.contains(event.relatedTarget)) setSearchOpen(false) }}>
        <input ref={searchInput} className="search-input" type="search" role="combobox" aria-label="Search dependency canvas" aria-autocomplete="list" aria-expanded={searchOpen}
          aria-controls={searchOpen ? resultListId : undefined} aria-activedescendant={searchOpen && activeResult >= 0 ? `${resultListId}-${activeResult}` : undefined}
          placeholder="Search workflows…" autoComplete="off" value={query} disabled={disabled} onFocus={() => setSearchOpen(Boolean(query.trim()))} onKeyDown={searchKey}
          onChange={event => { setQuery(event.target.value); setSearchOpen(Boolean(event.target.value.trim())); setActiveResult(-1) }} />
        {searchOpen && <ul className="dependency-search-results" id={resultListId} role="listbox" aria-label="Matching workflows">
          {results.map((workflow, index) => <li key={workflow.workflowId} id={`${resultListId}-${index}`} role="option" aria-selected={activeResult === index} aria-label={workflow.name}
            onMouseDown={event => event.preventDefault()} onClick={() => chooseResult(workflow)}>
            <strong>{workflow.name}</strong>
            {definitions?.find(row => String(row.WORKFLOW_ID) === workflow.workflowId)?.WORKFLOW_GROUP && <small>{definitions.find(row => String(row.WORKFLOW_ID) === workflow.workflowId).WORKFLOW_GROUP}</small>}
          </li>)}
          {!results.length && <li className="dependency-search-no-results" role="presentation">No workflows found.</li>}
        </ul>}
      </div>
      <div className="dependency-toolbar-actions">
      {historyAction}
      <button className="button" type="button" disabled={disabled} onClick={() => {
        const arranged = layoutNodes(workflows.filter(row => visibleIds.has(row.workflowId)), rules, technologies)
        setNodes(current => current.map(node => node.type === 'workflow' && matches.has(node.id) ? { ...node, position: arranged.find(item => item.id === node.id)?.position || node.position } : node))
        requestAnimationFrame(() => instance.current?.fitView({ padding: 0.15 }))
      }}>Arrange workflows</button>
      {actions}
      </div>
    </div>
    {viewTabs}
    {activePlans.length > 0 && <section className="dependency-plan-legend" aria-label="Active plan colors">
      <div className="dependency-plan-legend-items">
        {activePlans.map(plan => <div key={plan.cascadeId} className={`dependency-plan-key${highlightedPlan === plan.cascadeId ? ' is-highlighted' : ''}`} style={{ '--plan-color': plan.color }}>
          <button type="button" className="dependency-plan-select" aria-label={`Highlight plan ${plan.planNumber}`} aria-pressed={selectedPlan === plan.cascadeId}
            onMouseEnter={() => setPreviewPlan(plan.cascadeId)} onMouseLeave={() => setPreviewPlan(null)}
            onFocus={() => setPreviewPlan(plan.cascadeId)} onBlur={() => setPreviewPlan(null)}
            onClick={() => setSelectedPlan(current => current === plan.cascadeId ? null : plan.cascadeId)}>
            <span className="dependency-plan-swatch" aria-hidden="true" /><span>Plan {plan.planNumber}<small>{plan.workflowCount} {plan.workflowCount === 1 ? 'workflow' : 'workflows'} in worksheet</small></span>
          </button>
          <button type="button" className="dependency-plan-open" aria-label={`Open plan ${plan.planNumber}`} title="Open saved plan and decisions"
            onClick={() => { setSelectedPlan(plan.cascadeId); onInspect?.(plan.workflowId, plan.cascadeId) }}>↗</button>
        </div>)}
        {selectedPlan && <button type="button" className="dependency-plan-reset" onClick={() => { setSelectedPlan(null); setPreviewPlan(null) }}>Show all plans</button>}
      </div>
    </section>}
    <div className="visually-hidden" role="status" aria-live="polite">{connectionSource ? `Connect ${connectionSource.port.label.toLowerCase()} from ${workflows.find(row => row.id === connectionSource.nodeId)?.name} to a child.` : ''}</div>
    {noteDialog && <NoteDialog note={noteDialog.note} onClose={() => setNoteDialog(null)} onSave={values => {
      if (noteDialog.note) setNodes(current => current.map(node => node.id === noteDialog.note.id ? { ...node, data: { ...node.data, ...values } } : node))
      else addNote(values)
      setNoteDialog(null)
    }} />}
    {viewMenu && createPortal(<div className="om-action-options" role="group" aria-label={`Actions for ${viewMenu.note ? 'Note' : viewMenu.workflow?.name || 'canvas'}`} ref={viewOptions}
      style={{ width: Math.min(252, window.innerWidth - 16), left: Math.max(8, Math.min(viewMenu.x, window.innerWidth - 260)), top: viewMenu.y, maxHeight: window.innerHeight - 16 }}
      onBlur={event => { if (!event.currentTarget.contains(event.relatedTarget)) setViewMenu(null) }}>
      <div className="om-action-heading"><span>{viewMenu.note ? 'Note actions' : viewMenu.workflow ? 'Workflow actions' : 'Canvas actions'}</span><strong>{viewMenu.note?.data.text || viewMenu.workflow?.name || 'Dependency configuration'}</strong></div>
      {viewMenu.workflow && <div className="om-action-section">{workflowActions?.(viewMenu.workflow).map(action => <button key={action.id} type="button" disabled={Boolean(action.reason)} title={action.reason || (workflowIds && action.id === 'runDownstream' ? 'Runs all downstream dependencies, including workflows outside this worksheet.' : undefined)} onClick={() => {
        setViewMenu(null); viewMenu.trigger?.focus({ preventScroll: true }); action.onClick()
      }}><ActionIcon name={action.icon} /><span>{action.label}</span></button>)}</div>}
      {onAddWorkflow && <div className="om-action-section"><button type="button" onClick={() => { setViewMenu(null); onAddWorkflow() }}><ActionIcon name="dag" /><span>Add workflow to this worksheet</span></button>
        {viewMenu.workflow && <button type="button" onClick={() => { onRemoveWorkflow(viewMenu.workflow); setViewMenu(null) }}><ActionIcon name="from" /><span>Remove workflow from this worksheet</span></button>}</div>}
      {viewMenu.note ? <div className="om-action-section"><button type="button" onClick={() => openNoteEditor(viewMenu.note)}><ActionIcon name="edit" /><span>Edit Note</span></button>
        <button type="button" onClick={() => removeNote(viewMenu.note.id)}><ActionIcon name="trash" /><span>Delete Note</span></button></div>
        : <div className="om-action-section"><button type="button" onClick={applyView}><ActionIcon name="dag" /><span>{viewMenu.workflow ? 'Show connected workflows' : workflowIds ? 'Show all workflows in this worksheet' : 'Show all workflows'}</span></button></div>}
      <div className="om-action-section"><button type="button" onClick={() => openNoteEditor()}><ActionIcon name="edit" /><span>Add Note</span></button></div>
    </div>, document.body)}
    <div ref={canvas} id="dependency-active-view" role="tabpanel" aria-labelledby={viewId ? `dependency-tab-${viewId}` : undefined} className="workflow-flow-canvas dependency-canvas" aria-label="Editable workflow dependencies"
      onPointerDownCapture={event => {
        if (event.button === 2) {
          rightPress.current = null
          const node = event.target.closest('.react-flow__node')
          if (event.target.closest('.react-flow__pane') && (!node || node.classList.contains('react-flow__node-note')) &&
              !event.target.closest('.react-flow__edge, .react-flow__handle')) {
            rightPress.current = { pointerId: event.pointerId, x: event.clientX, y: event.clientY, distance: 0, nodeId: node?.dataset.id }
          }
        }
        if (![0, 2].includes(event.button)) return
        const note = event.target.closest('.react-flow__node-note')
        if (!note || (event.button === 0 && event.target.closest('.dependency-note-heading, .react-flow__resize-control'))) return
        setPanningNoteId(note.dataset.id); setViewMenu(null)
      }}
      onPointerMoveCapture={event => {
        const press = rightPress.current
        if (press?.pointerId === event.pointerId) press.distance = Math.max(press.distance, Math.hypot(event.clientX - press.x, event.clientY - press.y))
      }}
      onPointerUpCapture={event => {
        const press = rightPress.current
        rightPress.current = null
        if (event.button !== 2 || press?.pointerId !== event.pointerId ||
            Math.max(press.distance, Math.hypot(event.clientX - press.x, event.clientY - press.y)) > 5) return
        // React Flow suppresses its pane menu after any pointer movement.
        // Wait for its pan gesture to finish, then allow normal click jitter.
        const node = press.nodeId ? instance.current?.getNode(press.nodeId) : null
        requestAnimationFrame(() => { if (canvas.current) openViewOptions(event, node) })
      }}>
      <div className="dependency-canvas-notices">
        {feedback}
        {notice && <div className="dependency-canvas-feedback" role="alert">{notice}</div>}
      </div>
      <ReactFlow nodes={displayedNodes} edges={edges} nodeTypes={nodeTypes} edgeTypes={edgeTypes} onNodesChange={onNodesChange} onInit={flow => { instance.current = flow }}
        onNodeClick={(event, node) => { if (node.type === 'workflow' && !event.target.closest('.react-flow__handle')) onInspect?.(node.id) }}
        onMoveEnd={onViewportChange} defaultViewport={initialViewport}
        onNodeContextMenu={(event, node) => {
          if (node.type === 'note') { event.preventDefault(); return }
          openViewOptions(event, node)
        }}
        onConnect={connect} onConnectStart={startConnection} onConnectEnd={endConnection}
        onClickConnectStart={startConnection} onClickConnectEnd={() => setConnectionSource(null)}
        isValidConnection={connection => !disabled && members.has(connection.source) && members.has(connection.target) && outcomePorts.some(port => `out-${port.port}` === connection.sourceHandle) && !workflowParentIssue(rows, connection.target, connection.source)}
        connectionLineType={ConnectionLineType.Straight} connectionLineStyle={{ stroke: connectionSource?.port.lineColor || connectionSource?.port.color || '#9a9ca5', strokeWidth: 4 }}
        onEdgeClick={(_event, edge) => { if (!disabled && !edge.data.reference) onEdit(rules.find(row => row.id === edge.id)) }}
        onEdgeContextMenu={(event, edge) => { if (edge.data.reference) { event.preventDefault(); event.stopPropagation() } }}
        nodesConnectable={!disabled} autoPanOnConnect={false} edgesReconnectable={false} multiSelectionKeyCode={null} selectionKeyCode={null} deleteKeyCode={null} autoPanOnNodeDrag={false} panOnDrag={[0, 1, 2]}
        zIndexMode="manual" fitView={!initialViewport} fitViewOptions={{ padding: 0.15 }} minZoom={0.08} maxZoom={1.6} proOptions={{ hideAttribution: true }}>
        <ConnectionCancellation canvas={canvas} disabled={disabled} onCancel={setConnectionSource} />
        <Background variant={BackgroundVariant.Lines} color="#252a35" gap={20} lineWidth={0.65} />
        <MiniMap pannable zoomable bgColor="#191c24" nodeColor={node => node.type === 'note' ? node.data.color : node.type === 'reference' ? '#414b5b' : '#65748a'} maskColor="rgba(0,0,0,.4)" />
        <Controls showInteractive={false} />
      </ReactFlow>
      {!matches.size && <div className="dependency-canvas-empty">No workflows to display.</div>}
    </div>
  </div>
})
