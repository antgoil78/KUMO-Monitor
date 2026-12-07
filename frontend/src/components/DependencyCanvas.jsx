import { useEffect, useMemo, useRef, useState } from 'react'
import { Background, Controls, MarkerType, MiniMap, ReactFlow, useNodesState } from '@xyflow/react'
import dagre from '@dagrejs/dagre'
import WorkflowNode from './WorkflowNode.jsx'
import { workflowParentIssue } from '../utils/orchestrationDependencies.js'
import '../pages/WorkflowFlow.css'
import './DependencyCanvas.css'

const nodeTypes = { workflow: WorkflowNode }
const width = 340, height = 152

function layoutNodes(workflows, rules) {
  const graph = new dagre.graphlib.Graph().setDefaultEdgeLabel(() => ({}))
  graph.setGraph({ rankdir: 'LR', ranksep: 180, nodesep: 65, marginx: 30, marginy: 30 })
  workflows.forEach(row => graph.setNode(row.workflowId, { width, height }))
  const ids = new Set(workflows.map(row => row.workflowId))
  rules.filter(row => ids.has(row.parentId) && ids.has(row.workflowId))
    .forEach(row => graph.setEdge(row.parentId, row.workflowId))
  dagre.layout(graph)
  return workflows.map(row => {
    const position = graph.node(row.workflowId)
    return { id: row.workflowId, type: 'workflow', position: { x: position.x - width / 2, y: position.y - height / 2 }, style: { width, height } }
  })
}

function ruleLabel(row) {
  const statuses = ['success', 'warning', 'error'].map(field => `${field}: ${row[field] === null ? 'ignore' : row[field] ? 'accept' : 'reject'}`)
  return `${row.allow ? 'Allow' : 'Skip'} · ${statuses.join(' · ')}${row.parentMustBeNewer ? ' · Newer parent' : ''}${row.sql ? ' · SQL' : ''}`
}

export default function DependencyCanvas({ rows, definitions, disabled, onAdd, onEdit }) {
  const [query, setQuery] = useState('')
  const [targetId, setTargetId] = useState('')
  const [draggedId, setDraggedId] = useState('')
  const [notice, setNotice] = useState('')
  const [nodes, setNodes, onNodesChange] = useNodesState([])
  const instance = useRef(null)
  const origin = useRef(null)
  const workflows = useMemo(() => rows.filter(row => !row.jobId && row.id === row.workflowId), [rows])
  const rules = useMemo(() => rows.filter(row => !row.jobId && row.parentId), [rows])
  const layout = useMemo(() => layoutNodes(workflows, rules), [workflows, rules])
  useEffect(() => {
    // Keep manual positions while editing rules. Arrange resets them explicitly.
    setNodes(current => layout.map(node => ({ ...node, position: current.find(item => item.id === node.id)?.position || node.position })))
  }, [layout, setNodes])

  const matches = new Set(workflows.filter(row => row.name.toLowerCase().includes(query.trim().toLowerCase())).map(row => row.workflowId))
  const targetIssue = targetId ? workflowParentIssue(rows, draggedId, targetId) : ''
  const displayedNodes = nodes.map(node => {
    const workflow = workflows.find(row => row.workflowId === node.id)
    const definition = definitions?.find(row => String(row.WORKFLOW_ID) === node.id)
    const port = { port: 'blue', color: '#4299ff' }
    return { ...node, hidden: !matches.has(node.id), draggable: !disabled,
      className: targetId === node.id ? `dependency-drop-${targetIssue ? 'invalid' : 'valid'}` : '',
      data: { label: workflow.name, description: definition?.WORKFLOW_GROUP || 'Dependency configuration', tone: 'neutral',
        dependencyEditor: true, parentCount: rules.filter(row => row.workflowId === node.id).length,
        jobCount: rows.filter(row => row.jobId && row.workflowId === node.id).length,
        inputs: [port], outputs: [port], isRelationshipRelated: true, disabled,
        onAdd: () => onAdd(workflow) } }
  })
  const edges = rules.map(row => {
    const color = row.allow ? '#4299ff' : '#ef5350'
    return { id: row.id, source: row.parentId, target: row.workflowId, sourceHandle: 'out-blue', targetHandle: 'in-blue',
      hidden: !matches.has(row.parentId) || !matches.has(row.workflowId), type: 'smoothstep', label: row.allow ? 'Parent rules' : 'Skip',
      ariaLabel: `${workflows.find(item => item.id === row.parentId)?.name || 'Unknown parent'} → ${row.name}: ${ruleLabel(row)}. Click to edit.`,
      domAttributes: { onKeyDown: event => { if (!disabled && ['Enter', ' '].includes(event.key)) { event.preventDefault(); onEdit(row) } } },
      style: { stroke: color, strokeWidth: 2 }, markerEnd: { type: MarkerType.ArrowClosed, color },
      labelStyle: { fill: '#d3d9e5', fontSize: 11 }, labelBgStyle: { fill: '#20232d' }, labelBgPadding: [8, 5], labelBgBorderRadius: 4 }
  })
  function dropTarget(node) {
    const center = { x: node.position.x + width / 2, y: node.position.y + height / 2 }
    return instance.current?.getNodes().filter(other => other.id !== node.id && !other.hidden)
      .find(other => center.x >= other.position.x && center.x <= other.position.x + width && center.y >= other.position.y && center.y <= other.position.y + height)
  }
  function stopDrag(_event, node) {
    const target = dropTarget(node)
    setTargetId(''); setDraggedId('')
    if (!target || disabled) return
    const issue = workflowParentIssue(rows, node.id, target.id)
    setNodes(current => current.map(item => item.id === node.id ? { ...item, position: origin.current || item.position } : item))
    if (issue) { setNotice(issue); return }
    setNotice('')
    onAdd(workflows.find(row => row.id === node.id), target.id)
  }
  return <div className="dependency-canvas-editor">
    <div className="od-grid-heading">
      <input className="search-input" type="search" aria-label="Search dependency canvas" placeholder="Search workflows…" value={query} onChange={event => setQuery(event.target.value)} />
      <button className="button" type="button" disabled={disabled} onClick={() => { setNodes(layout); requestAnimationFrame(() => instance.current?.fitView({ padding: 0.15 })) }}>Arrange workflows</button>
    </div>
    <p className="od-help">Drag a child onto its parent and drop when the parent is highlighted. Review the parent → child rules in the dialog. Click a connection to edit or remove its rules, or use + Add parent on a workflow.</p>
    <div className="dependency-canvas-feedback" role="status" aria-live="polite">{targetId ? targetIssue || `Release to make ${workflows.find(row => row.id === targetId)?.name} the parent of ${workflows.find(row => row.id === draggedId)?.name}.` : notice || 'Connections point from parent to child. Changes stay in your draft until saved.'}</div>
    <div className="workflow-flow-canvas dependency-canvas" aria-label="Editable workflow dependencies">
      <ReactFlow nodes={displayedNodes} edges={edges} nodeTypes={nodeTypes} onNodesChange={onNodesChange} onInit={flow => { instance.current = flow }}
        onNodeDragStart={(_event, node) => { origin.current = { ...node.position }; setDraggedId(node.id); setNotice('') }}
        onNodeDrag={(_event, node) => setTargetId(dropTarget(node)?.id || '')} onNodeDragStop={stopDrag}
        onEdgeClick={(_event, edge) => { if (!disabled) onEdit(rules.find(row => row.id === edge.id)) }}
        nodesConnectable={false} multiSelectionKeyCode={null} selectionKeyCode={null} deleteKeyCode={null} autoPanOnNodeDrag={false}
        fitView fitViewOptions={{ padding: 0.15 }} minZoom={0.08} maxZoom={1.6} proOptions={{ hideAttribution: true }}>
        <Background color="rgba(154,156,165,.18)" gap={24} size={1} />
        <MiniMap pannable zoomable nodeColor="#787b84" maskColor="rgba(24,26,32,.72)" />
        <Controls showInteractive={false} />
      </ReactFlow>
      {!matches.size && <div className="dependency-canvas-empty">No workflows match your search.</div>}
    </div>
  </div>
}
