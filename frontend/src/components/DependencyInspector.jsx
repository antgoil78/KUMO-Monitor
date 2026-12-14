import { useId, useState } from 'react'
import { dagExecution, dagTone } from '../utils/workflowDag.js'
import DependencyExecutionPlans from './DependencyExecutionPlans.jsx'
import StatusBadge from './StatusBadge.jsx'
import { planRequests, requestStatus } from '../utils/monitorActivity.js'
import { dependencyWorkflowStatus } from '../utils/dependencyWorkflow.js'

const shown = value => value === undefined || value === null || value === '' ? '—' : String(value)
function Properties({ values }) {
  return <dl className="dependency-properties">{values.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{shown(value)}</dd></div>)}</dl>
}
function RunStatus({ live, job }) {
  if (!live || (job && !job.run && !job.lastResult)) return <span className="dependency-detail-status">Status unavailable</span>
  const execution = dagExecution(live, job)
  const status = job ? { tone: dagTone(execution), label: ['NO PLAN', 'UNAVAILABLE'].includes(execution.state) ? execution.result : execution.state } : dependencyWorkflowStatus(live)
  return <span className={`dependency-detail-status is-${status.tone}`}><i aria-hidden="true" />{status.label}</span>
}

export default function DependencyInspector({ workflowId, rows, definitions, jobs, live, source, onTabChange, onClose }) {
  const [tab, setTab] = useState('tasks')
  const [selection, setSelection] = useState(null)
  const selectedJobId = selection?.jobId
  const [planId, setPlanId] = useState(null)
  const id = useId()
  const tabs = [{ key: 'tasks', label: 'Tasks' }, { key: 'properties', label: 'Properties' }, { key: 'plans', label: 'Execution plans' }]
  function selectTab(key) { setTab(key); onTabChange?.() }
  const workflow = rows.find(row => row.id === workflowId && !row.jobId)
  const definition = definitions?.find(row => String(row.WORKFLOW_ID) === workflowId)
  const assigned = rows.filter(row => row.jobId && row.workflowId === workflowId)
    .map(row => ({ row, definition: jobs?.find(job => String(job.JOB_ID) === String(row.jobId)), live: live?.jobs?.find(job => String(job.JOB_ID) === String(row.jobId)) }))
  const tasks = assigned.flatMap(item => {
    const requests = source === 'POSTGRES' && live ? planRequests(live, { JOB_ID: String(item.row.jobId) }) : []
    return (requests.length ? requests : [null]).map((request, index) => ({ ...item, request,
      key: `${item.row.id}:${request?.cascadeId || 'none'}:${request?.requestRunId || request?.runId || request?.requestId || index}` }))
  })
  function selectTask(task) { setSelection({ jobId: String(task.row.jobId), key: task.key }) }
  const selected = assigned.find(job => String(job.row.jobId) === selectedJobId)
  const enabled = definition?.IS_ENABLED ?? live?.IS_ENABLED
  if (!workflow) return null
  const job = selected?.definition
  const command = job?.JOB_TYPE === 'DBT' ? job.DBT_COMMAND : job?.SQL_COMMAND || job?.COMMAND_LINE
  return <section className={`dependency-inspector${tab === 'plans' ? ' has-execution-plans' : ''}`} aria-label={`Details for ${workflow.name}`}>
    <div className="dependency-inspector-bar">
      <div role="tablist" aria-label="Object details" className="dependency-inspector-tabs" onKeyDown={event => {
        if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return
        event.preventDefault()
        const index = tabs.findIndex(item => item.key === (event.target.dataset.detailTab || tab))
        const next = tabs[event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1 : (index + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length].key
        selectTab(next); event.currentTarget.querySelector(`[data-detail-tab="${next}"]`)?.focus()
      }}>
        {tabs.map(({ key, label }) => <button key={key} type="button" role="tab" data-detail-tab={key} id={`${id}-${key}`} aria-controls={`${id}-panel`} aria-selected={tab === key} tabIndex={tab === key ? 0 : -1} onClick={() => selectTab(key)}>{label}</button>)}
      </div>
      <strong title={workflow.name}>{workflow.name}</strong><RunStatus live={live} />
      <button type="button" className="dependency-inspector-close" aria-label="Close details" onClick={onClose}>×</button>
    </div>
    <div role="tabpanel" id={`${id}-panel`} aria-labelledby={`${id}-${tab}`} className="dependency-inspector-content" tabIndex={0}>
      {tab === 'plans' ? <DependencyExecutionPlans workflowId={workflowId} source={source} initialPlanId={planId} /> : tab === 'properties' ? <Properties values={[
        ['Workflow', workflow.name], ['Group', definition?.WORKFLOW_GROUP ?? live?.WORKFLOW_GROUP],
        ['Enabled', enabled === undefined ? 'Unavailable' : enabled ? 'Yes' : 'No'], ['Execution mode', definition?.JOB_EXECUTION_MODE ?? live?.JOB_EXECUTION_MODE],
        ['Assigned jobs', assigned.length], ['Schedule', definition?.SCHEDULE ?? live?.SCHEDULE],
        ['Description', definition?.DESCRIPTION], ['Workflow ID', workflowId]
      ]} /> : <div className={`dependency-task-content ${selected ? 'has-selection' : ''}`}>
        <div className="dependency-task-list">
          {assigned.length ? <table><thead><tr><th>Job</th><th>Type</th><th>Enabled</th><th>Run status</th><th>Execution plan ID</th></tr></thead>
            <tbody>{tasks.map(task => {
              const { row, definition: job, live: jobLive, request } = task
              return <tr key={task.key} data-plan-id={request?.cascadeId || undefined} className={selection?.key === task.key ? 'is-selected' : ''} onClick={() => selectTask(task)}>
                <td><button type="button" aria-pressed={selection?.key === task.key} onClick={() => selectTask(task)}>{job?.JOB_NAME || row.name}</button></td>
                <td>{shown(job?.JOB_TYPE)}</td><td>{job?.IS_ENABLED === undefined ? '—' : job.IS_ENABLED ? 'Yes' : 'No'}</td>
                <td>{request ? <StatusBadge status={requestStatus(request)} /> : <RunStatus live={live} job={jobLive || {}} />}</td>
                <td>{request?.cascadeId ? <button type="button" className="dependency-task-plan-link" title={`View execution plan ${request.cascadeId}`} aria-label={`View execution plan ${request.cascadeId}`} onClick={event => {
                  event.stopPropagation(); setPlanId(request.cascadeId); selectTab('plans')
                }}><code>{request.cascadeId}</code></button> : '—'}</td>
              </tr>
            })}</tbody></table> : <p className="dependency-detail-empty">No jobs assigned to this workflow.</p>}
        </div>
        {selected && <aside className="dependency-job-details" aria-label={`Job details for ${job?.JOB_NAME || selected.row.name}`}>
          <strong>{job?.JOB_NAME || selected.row.name}</strong>
          <Properties values={[
            ['Type', job?.JOB_TYPE], ['Layer', job?.JOB_LAYER], ['Description', job?.DESCRIPTION],
            ...(job?.JOB_TYPE === 'DBT' ? [['Target', job.DBT_TARGET], ['Project', job.DBT_PROJECT_FQN], ['Workspace', job.DBT_WORKSPACE]] : []),
            ['Job ID', selected.row.jobId]
          ]} />
          {command && <><h4>{job.JOB_TYPE === 'DBT' ? 'dbt command' : 'SQL / command'}</h4><pre>{command}</pre></>}
          {!job && <p>Job definition is unavailable.</p>}
        </aside>}
      </div>}
    </div>
  </section>
}
