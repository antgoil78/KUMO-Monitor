import { Handle, Position } from '@xyflow/react'
import StatusBadge from './StatusBadge.jsx'

export default function WorkflowNode({ id, data }) {
  const handlesVisible = data.isRelationshipFocus || data.isRelationshipRelated
  return (
    <div className={`workflow-flow-group tone-${data.tone} ${data.isRelationshipFocus ? 'relationship-focus' : ''}`}>
      {(data.inputs || []).map((input, index) => <Handle key={`in-${input.port}`} id={`in-${input.port}`} type="target" position={Position.Left} className={`workflow-flow-handle ${handlesVisible ? 'visible' : ''}`} style={{ top: `${32 + index * 24}%`, background: input.color }} />)}
      <div className="workflow-flow-group-icon" aria-hidden="true">⌘</div>
      <div className="workflow-flow-group-copy"><span>Workflow</span><strong>{data.label}</strong><small>{data.description}</small></div>
      <div className="workflow-flow-expand-state">
        <span>{data.jobCount} jobs</span>
        {!data.dependencyEditor && <button className="nodrag nowheel" type="button" aria-label={`${data.expanded ? 'Collapse' : 'Expand'} ${data.label} jobs`} aria-expanded={data.expanded} onPointerDown={event => event.stopPropagation()} onClick={event => { event.stopPropagation(); data.onToggle(id) }}>{data.expanded ? '−' : '+'}</button>}
      </div>
      {data.dependencyEditor ? <div className="workflow-flow-dependency-rules">
        <small>{data.parentCount ? `${data.parentCount} parent${data.parentCount === 1 ? '' : 's'} · All rules must pass` : 'No parent dependencies'}</small>
        <button className="button nodrag nowheel" type="button" aria-label={`Add parent for ${data.label}`} disabled={data.disabled} onClick={() => data.onAdd(id)}>+ Add parent</button>
      </div> : <><ExecutionSummary data={data} />
      <div className="workflow-flow-run-row">
        <button className="button nodrag nowheel" type="button" aria-label={`Run ${data.label}`} disabled={Boolean(data.runUnavailable)} title={data.runUnavailable || `Start ${data.label}`} onPointerDown={event => event.stopPropagation()} onClick={event => { event.stopPropagation(); data.onRun(id) }}>▶ Run</button>
        <small title={data.waitDetails || data.runUnavailable}>{data.waitDetails || data.runUnavailable}</small>
      </div></>}
      {(data.outputs || []).map((output, index) => <Handle key={`out-${output.port}`} id={`out-${output.port}`} type="source" position={Position.Right} className={`workflow-flow-handle ${handlesVisible ? 'visible' : ''}`} style={{ top: `${32 + index * 24}%`, background: output.color }} />)}
    </div>
  )
}

export function ExecutionSummary({ data }) {
  return <div className="workflow-flow-execution" title={data.waitDetails}>
    <div aria-label="Last result"><small>Last result</small><StatusBadge status={data.result} showIcon={false} /></div>
    <div aria-label="State"><small>State</small><span><StatusBadge status={data.state} count={data.state === 'WAITING' ? data.waitingCount : undefined} showIcon={false} />{data.waitingCount > 0 && data.state !== 'WAITING' && <StatusBadge status="WAITING" count={data.waitingCount} showIcon={false} />}</span></div>
  </div>
}
