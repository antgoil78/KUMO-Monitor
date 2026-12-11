import { useId, useState } from 'react'
import { dagExecution, dagTone } from '../utils/workflowDag.js'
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

export default function DependencyInspector({ workflowId, rows, definitions, jobs, live, onClose }) {
  const [tab, setTab] = useState('tasks')
  const [selectedJobId, setSelectedJobId] = useState(null)
  const id = useId()
  const workflow = rows.find(row => row.id === workflowId && !row.jobId)
  const definition = definitions?.find(row => String(row.WORKFLOW_ID) === workflowId)
  const assigned = rows.filter(row => row.jobId && row.workflowId === workflowId)
    .map(row => ({ row, definition: jobs?.find(job => String(job.JOB_ID) === String(row.jobId)), live: live?.jobs?.find(job => String(job.JOB_ID) === String(row.jobId)) }))
  const selected = assigned.find(job => String(job.row.jobId) === selectedJobId)
  const enabled = definition?.IS_ENABLED ?? live?.IS_ENABLED
  if (!workflow) return null
  const job = selected?.definition
  const command = job?.JOB_TYPE === 'DBT' ? job.DBT_COMMAND : job?.SQL_COMMAND || job?.COMMAND_LINE
  return <section className="dependency-inspector" aria-label={`Details for ${workflow.name}`}>
    <div className="dependency-inspector-bar">
      <div role="tablist" aria-label="Object details" className="dependency-inspector-tabs" onKeyDown={event => {
        if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return
        event.preventDefault()
        const next = event.key === 'Home' ? 'tasks' : event.key === 'End' ? 'properties' : tab === 'tasks' ? 'properties' : 'tasks'
        setTab(next); event.currentTarget.querySelector(`[data-detail-tab="${next}"]`)?.focus()
      }}>
        {['tasks', 'properties'].map(key => <button key={key} type="button" role="tab" data-detail-tab={key} id={`${id}-${key}`} aria-controls={`${id}-panel`} aria-selected={tab === key} tabIndex={tab === key ? 0 : -1} onClick={() => setTab(key)}>{key === 'tasks' ? 'Tasks' : 'Properties'}</button>)}
      </div>
      <strong title={workflow.name}>{workflow.name}</strong><RunStatus live={live} />
      <button type="button" className="dependency-inspector-close" aria-label="Close details" onClick={onClose}>×</button>
    </div>
    <div role="tabpanel" id={`${id}-panel`} aria-labelledby={`${id}-${tab}`} className="dependency-inspector-content" tabIndex={0}>
      {tab === 'properties' ? <Properties values={[
        ['Workflow', workflow.name], ['Group', definition?.WORKFLOW_GROUP ?? live?.WORKFLOW_GROUP],
        ['Enabled', enabled === undefined ? 'Unavailable' : enabled ? 'Yes' : 'No'], ['Execution mode', definition?.JOB_EXECUTION_MODE ?? live?.JOB_EXECUTION_MODE],
        ['Assigned jobs', assigned.length], ['Schedule', definition?.SCHEDULE ?? live?.SCHEDULE],
        ['Description', definition?.DESCRIPTION], ['Workflow ID', workflowId]
      ]} /> : <div className={`dependency-task-content ${selected ? 'has-selection' : ''}`}>
        <div className="dependency-task-list">
          {assigned.length ? <table><thead><tr><th>Job</th><th>Type</th><th>Enabled</th><th>Run status</th></tr></thead>
            <tbody>{assigned.map(({ row, definition: job, live: jobLive }) => <tr key={row.id} className={selectedJobId === String(row.jobId) ? 'is-selected' : ''} onClick={() => setSelectedJobId(String(row.jobId))}>
              <td><button type="button" aria-pressed={selectedJobId === String(row.jobId)} onClick={() => setSelectedJobId(String(row.jobId))}>{job?.JOB_NAME || row.name}</button></td>
              <td>{shown(job?.JOB_TYPE)}</td><td>{job?.IS_ENABLED === undefined ? '—' : job.IS_ENABLED ? 'Yes' : 'No'}</td><td><RunStatus live={live} job={jobLive || {}} /></td>
            </tr>)}</tbody></table> : <p className="dependency-detail-empty">No jobs assigned to this workflow.</p>}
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
