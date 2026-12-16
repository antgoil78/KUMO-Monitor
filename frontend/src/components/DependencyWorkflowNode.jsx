import { Handle, Position } from '@xyflow/react'
import { dependencyTileWidth } from '../utils/dependencyWorkflow.js'
import { combinedExecutionTitle } from '../utils/dependencyPlans.js'

function WorkflowSymbol() {
  return <svg viewBox="0 0 32 32" fill="none" stroke="currentColor" strokeWidth="1.8" aria-hidden="true"><rect x="11" y="3" width="10" height="8" rx="2" /><path d="M16 11v6M7 22v-5h18v5" /><rect x="2" y="22" width="10" height="7" rx="2" /><rect x="20" y="22" width="10" height="7" rx="2" /></svg>
}

function RunIndicator({ status }) {
  if (status.tone === 'neutral') return null
  return <span className={`dependency-run-indicator is-${status.tone}`} role="img" aria-label={status.label} title={status.label}>
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      {status.tone === 'running' ? <circle className="dependency-run-spinner" cx="12" cy="12" r="8" strokeDasharray="36 15" />
        : status.tone === 'success' ? <path d="m6 12 4 4 8-8" />
          : status.tone === 'failed' ? <path d="m7 7 10 10M17 7 7 17" />
            : status.tone === 'waiting' ? <><circle cx="12" cy="12" r="8" /><path d="M12 7v5l3 2" /></>
              : <><path d="M12 6v8" /><circle cx="12" cy="18" r=".8" fill="currentColor" stroke="none" /></>}
    </svg>
  </span>
}

export default function DependencyWorkflowNode({ data }) {
  const kinds = data.technologies.length ? data.technologies : ['WORKFLOW']
  const combined = data.plans?.filter(plan => plan.combinedExecution) || []
  function keyboardConnect(event) {
    if (!data.disabled && ['Enter', ' '].includes(event.key)) {
      event.preventDefault(); event.stopPropagation(); event.currentTarget.click()
    }
  }
  return <div className={`dependency-workflow${data.isRelationshipFocus ? ' relationship-focus' : ''}${data.enabled === false ? ' is-disabled' : ''}${data.reference ? ' is-reference' : ''}`} title={`${data.label}\n${data.reference ? 'Outside this worksheet · Read-only dependency' : data.status.label}${!data.reference && data.enabled === false ? '\nWorkflow disabled' : ''}`}>
    {!data.reference && data.plans?.length > 0 && <nav className="dependency-plan-markers nodrag nopan nowheel" aria-label={`Active plans for ${data.label}`} onPointerDown={event => event.stopPropagation()} onDoubleClick={event => event.stopPropagation()} onKeyDown={event => event.stopPropagation()}>
      {data.plans.map(plan => <button key={plan.cascadeId} type="button" className="dependency-plan-marker" style={{ '--plan-color': plan.color }} data-plan-id={plan.cascadeId}
        aria-label={`Open plan ${plan.planNumber} for ${data.label}`} title={`Plan ${plan.planNumber} · ${plan.planStatus || plan.status}${plan.combinedExecution ? ' (combined execution) · ' + combinedExecutionTitle(plan.combinedExecution) : ''} · Click for details`}
        onMouseEnter={() => data.onPreviewPlan?.(plan.cascadeId)} onMouseLeave={() => data.onPreviewPlan?.(null)}
        onFocus={() => data.onPreviewPlan?.(plan.cascadeId)} onBlur={() => data.onPreviewPlan?.(null)}
        onClick={event => { event.stopPropagation(); data.onOpenPlan?.(plan.cascadeId) }}><span className="dependency-plan-swatch" aria-hidden="true" /></button>)}
    </nav>}
    <div className={`dependency-workflow-tile workflow-flow-group-icon${kinds.length > 1 ? ' is-mixed' : ''}`} style={{ width: dependencyTileWidth(data.technologies) }}>
      {!data.reference && data.plans?.length > 0 && <div className="dependency-plan-stripes" aria-hidden="true">{data.plans.map(plan => <span key={plan.cascadeId} style={{ background: plan.color }} />)}</div>}
      {data.inputs.map(input => <Handle key={input.port} id={`in-${input.port}`} type="target" position={Position.Left}
        className="workflow-flow-handle visible dependency-port dependency-port-input" style={{ top: '50%', background: input.color }}
        isConnectable={!data.disabled} isConnectableStart={false} isConnectableEnd={!data.disabled} title={`Dependency input for ${data.label}`} aria-label={`Dependency input for ${data.label}`}
        role={data.reference ? undefined : 'button'} aria-hidden={data.reference || undefined} tabIndex={data.disabled ? -1 : 0} onKeyDown={keyboardConnect} />)}
      <div className="dependency-workflow-symbols">
        {kinds.map(kind => kind === 'WORKFLOW' ? <span className="dependency-workflow-symbol" key={kind} role="img" aria-label="Workflow"><WorkflowSymbol /></span>
          : <img className="dependency-workflow-symbol" key={kind} src={`/brand/${kind === 'DBT' ? 'dbt' : 'snowflake'}.svg`} alt={kind === 'DBT' ? 'DBT' : 'Snowflake'} draggable="false" />)}
      </div>
      {data.outputs.map((output, index) => <Handle key={output.port} id={`out-${output.port}`} type="source" position={Position.Right}
        className={`workflow-flow-handle visible dependency-port dependency-port-${output.port}`} style={{ top: `${25 + index * 25}%`, background: output.color }}
        isConnectable={!data.disabled} isConnectableStart={!data.disabled} isConnectableEnd={false}
        title={`${output.label} output for ${data.label}`} aria-label={`${output.label} output for ${data.label}`}
        role={data.reference ? undefined : 'button'} aria-hidden={data.reference || undefined} tabIndex={data.disabled ? -1 : 0} onKeyDown={keyboardConnect} />)}
      {!data.reference && <RunIndicator status={data.status} />}
    </div>
    <strong className="dependency-workflow-name" title={data.label}>{data.label}</strong>
    {!data.reference && combined.length > 0 && <small className="dependency-combined-execution" title={[...new Set(combined.map(plan => combinedExecutionTitle(plan.combinedExecution)))].join('\n')}>(combined execution)</small>}
    {data.reference && <small className="dependency-reference-label">External dependency</small>}
  </div>
}
