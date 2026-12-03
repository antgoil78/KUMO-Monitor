const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' })
const missing = value => value == null || value === '' || (typeof value === 'number' && !Number.isFinite(value)) || (Array.isArray(value) && (!value.length || value.every(missing)))

function compare(left, right, direction) {
  // Empty cells stay at the bottom in either direction.
  if (missing(left) || missing(right)) return missing(left) === missing(right) ? 0 : missing(left) ? 1 : -1
  if (Array.isArray(left) && Array.isArray(right)) {
    for (let index = 0; index < Math.min(left.length, right.length); index++) {
      const result = compare(left[index], right[index], direction)
      if (result) return result
    }
    return (left.length - right.length) * direction
  }
  return (typeof left === 'number' && typeof right === 'number' ? left - right : collator.compare(String(left), String(right))) * direction
}

export function nextTableSort(sort, key) {
  return { key, direction: sort.key === key && sort.direction === 'asc' ? 'desc' : 'asc' }
}

export function sortTableRows(rows, sort, value, name) {
  const direction = sort.direction === 'desc' ? -1 : 1
  return rows.map((row, index) => ({ row, index, value: value(row, sort.key), name: name(row) }))
    .sort((left, right) => compare(left.value, right.value, direction) || compare(left.name, right.name, 1) || left.index - right.index)
    .map(item => item.row)
}

export function dateSortValue(value) {
  if (!value) return null
  const time = Date.parse(value)
  return Number.isFinite(time) ? time : null
}

export function durationSortValue(run, now) {
  const start = dateSortValue(run?.start)
  const end = dateSortValue(run?.end) ?? (['RUNNING', 'CLAIMED', 'STARTED'].includes(run?.status) ? now : null)
  return start == null || end == null ? null : Math.max(0, end - start)
}
