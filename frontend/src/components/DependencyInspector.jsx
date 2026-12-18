import { useId, useState } from 'react'
import { dagExecution, dagTone } from '../utils/workflowDag.js'
import DependencyExecutionPlans from './DependencyExecutionPlans.jsx'
import DependencyExecutionLog from './DependencyExecutionLog.jsx'
import StatusBadge from './StatusBadge.jsx'
import { taskPlanEntries, requestStatus } from '../utils/monitorActivity.js'
import { dependencyWorkflowStatus } from '../utils/dependencyWorkflow.js'
import { combinedExecutionTitle } from '../utils/dependencyPlans.js'

const shown = value => value === undefined || value === null || value === '' ? '—' : String(value)
function Properties({ values }) {
  return <dl className="dependency-properties">{values.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{shown(value)}</dd></div>)}</dl>
}
function RunStatus({ live, job }) {
  if (!live || (job && !job.run && !job.lastResult)) return <span className="dependency-detail-status">Status unavailable</span>
  const execution = dagExecution(job ? { ...live, planning: { status: 'NO PLAN' } } : live, job)
  const status = job ? { tone: dagTone(execution), label: ['NO PLAN', 'UNAVAILABLE'].includes(execution.state) ? execution.result : execution.state } : dependencyWorkflowStatus(live)
  return <span className={`dependency-detail-status is-${status.tone}`}><i aria-hidden="true" />{status.label}</span>
}

export default function DependencyInspector({ workflowId, rows, definitions, jobs, live, source, onTabChange, onClose, initialPlanId = null }) {
  const [tab, setTab] = useState(initialPlanId ? 'plans' : 'tasks')
  const [selection, setSelection] = useState(null)
  const [detailMode, setDetailMode] = useState('info')
  const selectedJobId = selection?.jobId
  const [planId, setPlanId] = useState(initialPlanId)
  const id = useId()
  const tabs = [{ key: 'tasks', label: 'Tasks' }, { key: 'properties', label: 'Properties' }, { key: 'plans', label: 'Execution plans' }, { key: 'log', label: 'Execution log' }]
  function selectTab(key) {
    setTab(key)
    if (key === 'log') {
      setDetailMode('log')
      if (!selection && tasks[0]) selectTask(tasks[0], 'log')
    } else if (key === 'tasks') setDetailMode('info')
    onTabChange?.()
  }
  const workflow = rows.find(row => row.id === workflowId && !row.jobId)
  const definition = definitions?.find(row => String(row.WORKFLOW_ID) === workflowId)
  const assigned = rows.filter(row => row.jobId && row.workflowId === workflowId)
    .map(row => ({ row, definition: jobs?.find(job => String(job.JOB_ID) === String(row.jobId)), live: live?.jobs?.find(job => String(job.JOB_ID) === String(row.jobId)) }))
  const tasks = assigned.flatMap(item => {
    const requests = source === 'POSTGRES' && live ? taskPlanEntries(live, item.live || { JOB_ID: String(item.row.jobId) }) : []
    return (requests.length ? requests : [null]).map((request, index) => ({ ...item, request,
      key: `${item.row.id}:${request?.cascadeId || 'none'}:${request?.requestRunId || request?.runId || request?.requestId || index}` }))
  })
  function selectTask(task, mode = 'info') {
    setSelection({ jobId: String(task.row.jobId), key: task.key, request: task.request })
    setDetailMode(mode)
  }
  const selected = assigned.find(job => String(job.row.jobId) === selectedJobId)
  const logTask = tasks.find(task => task.key === selection?.key) || (selected ? { ...selected, key: selection.key, request: selection.request } : tasks[0])
  const enabled = definition?.IS_ENABLED ?? live?.IS_ENABLED
  if (!workflow) return null
  const job = selected?.definition
  const selectedPlan = logTask?.request || selected?.live?.run
  const command = job?.JOB_TYPE === 'DBT' ? job.DBT_COMMAND : job?.SQL_COMMAND || job?.COMMAND_LINE
  return <section className={`dependency-inspector${tab === 'plans' ? ' has-execution-plans' : ['tasks', 'log'].includes(tab) && detailMode === 'log' && selected ? ' has-execution-log' : ''}`} aria-label={`Details for ${workflow.name}`}>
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
          {assigned.length ? <table><thead><tr><th>Job</th><th>Type</th><th>Enabled</th><th>Run status</th><th>Execution plan</th></tr></thead>
            <tbody>{tasks.map(task => {
              const { row, definition: job, live: jobLive, request } = task
              const plan = request || jobLive?.run
              return <tr key={task.key} data-plan-id={plan?.cascadeId || undefined} className={selection?.key === task.key ? 'is-selected' : ''} onClick={() => selectTask(task)}>
                <td><button type="button" aria-pressed={selection?.key === task.key && detailMode === 'info'}>{job?.JOB_NAME || row.name}</button></td>
                <td>{shown(job?.JOB_TYPE)}</td><td>{job?.IS_ENABLED === undefined ? '—' : job.IS_ENABLED ? 'Yes' : 'No'}</td>
                <td className="dependency-task-status" onClick={event => { event.stopPropagation(); selectTask(task, 'log') }}><button type="button" aria-label={`View execution log for ${job?.JOB_NAME || row.name}`} aria-pressed={selection?.key === task.key && detailMode === 'log'}>
                  {request ? <StatusBadge status={requestStatus(request)} /> : <RunStatus live={live} job={jobLive || {}} />}
                </button></td>
                <td>{plan?.cascadeId ? <><button type="button" className="dependency-task-plan-link" aria-label={`View execution plan ${plan.cascadeId}`} onClick={event => {
                  event.stopPropagation(); setPlanId(plan.cascadeId); selectTab('plans')
                }}><code className="dependency-task-plan-id">{plan.planNumber != null ? `Plan ${plan.planNumber}` : plan.cascadeId}</code></button>{plan.combinedExecution && <small title={combinedExecutionTitle(plan.combinedExecution)}> (combined execution)</small>}</> : '—'}</td>
              </tr>
            })}</tbody></table> : <p className="dependency-detail-empty">No jobs assigned to this workflow.</p>}
        </div>
        {selected && <aside className={`dependency-job-details${detailMode === 'log' ? ' is-execution-log' : ''}`} aria-label={`${detailMode === 'log' ? 'Execution log' : 'Job details'} for ${job?.JOB_NAME || selected.row.name}`}>
          <strong>{job?.JOB_NAME || selected.row.name}</strong>
          {detailMode === 'log' ? <DependencyExecutionLog workflowId={workflowId} source={source} task={logTask} /> : <>
          <Properties values={[
            ['Type', job?.JOB_TYPE], ['Layer', job?.JOB_LAYER], ['Description', job?.DESCRIPTION],
            ...(job?.JOB_TYPE === 'DBT' ? [['Target', job.DBT_TARGET], ['Project', job.DBT_PROJECT_FQN], ['Workspace', job.DBT_WORKSPACE]] : []),
            ['Job ID', selected.row.jobId]
          ]} />
          {command && <><h4>{job.JOB_TYPE === 'DBT' ? 'dbt command' : 'SQL / command'}</h4><pre>{command}</pre></>}
          {!job && <p>Job definition is unavailable.</p>}
          {selectedPlan?.cascadeId && <button type="button" className="dependency-task-plan-link" aria-label={`View execution plan ${selectedPlan.cascadeId}`} onClick={() => {
            setPlanId(selectedPlan.cascadeId); selectTab('plans')
          }}>View execution plan</button>}
          </>}
        </aside>}
      </div>}
    </div>
  </section>
}
