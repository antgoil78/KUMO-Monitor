// Stable across worksheets, refreshes and completed plans leaving the monitor.
const colors = ['#2563eb', '#a855c4', '#d4780a', '#008b8b', '#d44086', '#687d13', '#7651d1', '#a65432']
const shapes = ['circle', 'diamond', 'square']

export function planAppearance(plan) {
  const index = Math.max(0, Number(plan.planNumber) - 1)
  return { color: colors[index % colors.length], shape: shapes[Math.floor(index / colors.length) % shapes.length] }
}

export function workflowPlans(row) {
  return [...new Map((row?.requests || []).filter(plan => plan.cascadeId && plan.planNumber != null)
    .map(plan => [plan.cascadeId, { ...plan, ...planAppearance(plan) }])).values()].sort((a, b) => a.planNumber - b.planNumber)
}

export function connectionPlans(parentPlans, childPlans) {
  // Both membership and the saved parent binding must match. A connection added
  // after acceptance must not look like part of an older execution plan.
  return childPlans.filter(child => parentPlans.some(parent => parent.cascadeId === child.cascadeId &&
    child.parentExecutionIds?.includes(parent.executionId || parent.runId)))
}
