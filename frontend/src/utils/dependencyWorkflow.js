import { dagExecution, dagTone } from './workflowDag.js'

// Only direct neighbours of visible worksheet members become references. Do
// not recursively expand them or turn hidden worksheet members into references.
export function worksheetReferences(rules, members, visible, knownIds) {
  const references = new Set()
  for (const rule of rules) {
    if (visible.has(rule.workflowId) && !members.has(rule.parentId) && knownIds.has(rule.parentId)) references.add(rule.parentId)
    if (visible.has(rule.parentId) && !members.has(rule.workflowId) && knownIds.has(rule.workflowId)) references.add(rule.workflowId)
  }
  return references
}

export function worksheetReferencePositions(nodes, rules, visible, references) {
  const byId = new Map(nodes.map(node => [node.id, node]))
  const occupied = nodes.filter(node => visible.has(node.id)).map(node => ({ ...node.position, ...node.style }))
  const positions = new Map()
  for (const id of [...references].sort()) {
    const node = byId.get(id)
    if (!node) continue
    const anchors = []
    for (const rule of rules) {
      const child = byId.get(rule.workflowId), parent = byId.get(rule.parentId)
      if (rule.parentId === id && visible.has(rule.workflowId) && child) anchors.push({ x: child.position.x - node.style.width - 100, y: child.position.y })
      if (rule.workflowId === id && visible.has(rule.parentId) && parent) anchors.push({ x: parent.position.x + parent.style.width + 100, y: parent.position.y })
    }
    if (!anchors.length) continue
    const position = { x: anchors.reduce((sum, item) => sum + item.x, 0) / anchors.length,
      y: anchors.reduce((sum, item) => sum + item.y, 0) / anchors.length }
    let collision
    while ((collision = occupied.find(item => position.x < item.x + item.width && position.x + node.style.width > item.x &&
      position.y < item.y + item.height && position.y + node.style.height > item.y))) position.y = collision.y + collision.height + 70
    positions.set(id, position)
    occupied.push({ ...position, ...node.style })
  }
  return positions
}

// Resolve assigned definitions, including disabled jobs, without using the
// currently executing subset or unrelated jobs in the shared catalog.
export function workflowTechnologies(rows, jobs) {
  const definitions = new Map((jobs || []).map(job => [String(job.JOB_ID), job]))
  const assigned = new Map()
  for (const row of rows) {
    if (!row.jobId) continue
    const type = String(definitions.get(String(row.jobId))?.JOB_TYPE || '').trim().toUpperCase()
    const kind = ['DBT', 'SQL'].includes(type) ? type : 'WORKFLOW'
    const id = String(row.workflowId)
    if (!assigned.has(id)) assigned.set(id, new Set())
    assigned.get(id).add(kind)
  }
  return new Map([...assigned].map(([id, kinds]) => [id, ['DBT', 'SQL', 'WORKFLOW'].filter(kind => kinds.has(kind))]))
}

export function dependencyNodeSize(technologies = []) {
  return { width: 196.8 + Math.max(0, technologies.length - 1) * 72, height: 165.6 }
}

export function dependencyTileWidth(technologies = []) {
  return 96 + Math.max(0, technologies.length - 1) * 76.8
}

export function dependencyNodeHandles(technologies = []) {
  const tileWidth = dependencyTileWidth(technologies)
  const left = (dependencyNodeSize(technologies).width - tileWidth) / 2
  // Match the tile's 96px height, 2px border and 25/50/75% output ports.
  // Explicit geometry keeps handles available before DOM measurement on reload.
  return [{ id: 'in-input', type: 'target', position: 'left', x: left + 2 - 6, y: 48 - 6, width: 12, height: 12 },
    ...['success', 'unconditional', 'failure'].map((port, index) => ({ id: `out-${port}`, type: 'source', position: 'right',
      x: left + tileWidth - 2 - 5, y: 2 + 92 * (index + 1) / 4 - 5, width: 10, height: 10 }))]
}

export function dependencyWorkflowStatus(workflow) {
  if (!workflow) return { tone: 'neutral', label: 'Run status unavailable' }
  const execution = dagExecution(workflow)
  // An active execution takes precedence over the last completed result.
  const tone = workflow.run?.status === 'RUNNING' ? 'running' : dagTone(execution)
  const labels = { running: 'Running', success: 'Successful run', failed: 'Failed run',
    warning: ['NEEDS REVIEW', 'BLOCKED'].includes(execution.state) ? 'Run needs attention' : 'Run completed with warnings',
    waiting: 'Waiting to run', neutral: 'No completed run' }
  return { tone, label: labels[tone] }
}
