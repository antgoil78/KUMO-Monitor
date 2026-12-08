// Capability checks for immediate actions against the saved configuration.
export function dependencyActions({ workflow, source, runsEnabled, busy, rulesDirty, unavailable, revision, monitorRevision }) {
  const common = busy ? 'An action is already in progress.'
    : rulesDirty ? 'Save or discard connection changes first.'
    : unavailable || !workflow ? 'Refresh live workflow status before using this action.'
    : source === 'POSTGRES' && revision != null && monitorRevision != null && String(revision) !== String(monitorRevision)
      ? 'Configuration changed. Refresh this page before using this action.' : ''
  const execution = common || (runsEnabled !== true ? 'Execution controls are disabled.' : '')
  const run = execution || (workflow?.IS_ENABLED === false ? 'Workflow is disabled.'
    : workflow?.canRun !== true ? workflow?.runUnavailable || 'Workflow cannot run right now.' : '')
  const postgres = source === 'POSTGRES'
  const recovery = workflow?.run?.recovery
  const recoveryPlan = workflow?.run?.recoveryPlan
  return {
    runOnly: run || (!postgres ? 'Running without downstream dependencies requires the PostgreSQL engine.' : !workflow?.graphId ? 'Workflow execution is unavailable.' : ''),
    runDownstream: run || (postgres && !workflow?.graphId ? 'Workflow execution is unavailable.'
      : workflow?.canRunWithChildren === false ? workflow.runWithChildrenUnavailable || 'Downstream workflows cannot run right now.' : ''),
    recover: execution || (!postgres ? 'Recovery requires the PostgreSQL engine.'
      : recovery?.canRecover && recovery.runId ? ''
        : recoveryPlan?.cascadeId && recoveryPlan.nodeId ? run : 'No recoverable execution is available for this workflow.'),
    state: common || (typeof workflow?.IS_ENABLED !== 'boolean' ? 'Workflow state is unavailable.' : '')
  }
}
