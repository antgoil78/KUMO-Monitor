// Stable across worksheets, refreshes and completed plans leaving the monitor.
const colors = ['#0066ff', '#ff8a00', '#009b55', '#e600a9', '#f2c500', '#7025d7',
  '#00aeca', '#e63232', '#8cbe00', '#87451b', '#14305f', '#ff78b1']

export function planAppearance(plan) {
  const index = Math.max(0, Number(plan.planNumber) - 1)
  return { color: colors[index % colors.length] }
}

export function workflowPlans(row) {
  return [...new Map((row?.requests || []).filter(plan => plan.cascadeId && plan.planNumber != null)
    .map(plan => [plan.cascadeId, { ...plan, ...planAppearance(plan) }])).values()].sort((a, b) => a.planNumber - b.planNumber)
}

export function combinedExecutionTitle(combined) {
  return `Plans ${combined.plans.map(plan => plan.planNumber ?? plan.id.slice(0, 8)).join(', ')} share one workflow execution.`
}

export function connectionPlans(parentPlans, childPlans) {
  // Both membership and the saved parent binding must match. A connection added
  // after acceptance must not look like part of an older execution plan.
  return childPlans.filter(child => parentPlans.some(parent => parent.cascadeId === child.cascadeId &&
    child.parentExecutionIds?.includes(parent.executionId || parent.runId)))
}
