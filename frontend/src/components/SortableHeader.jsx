import { nextTableSort } from '../utils/tableSorting.js'
import './SortableHeader.css'

export default function SortableHeader({ column, sort, onSort }) {
  const active = sort.key === column.key
  const next = nextTableSort(sort, column.key)
  return <th scope="col" aria-label={column.label} aria-sort={active ? sort.direction === 'asc' ? 'ascending' : 'descending' : 'none'}>
    <button className="table-sort-button" type="button" aria-label={`Sort by ${column.label}`} title={`${column.hint || column.label} · Sort ${next.direction === 'asc' ? 'ascending' : 'descending'}`} onClick={() => onSort(next)}>
      <span>{column.label}</span><span className="table-sort-direction" aria-hidden="true" data-direction={active ? sort.direction === 'asc' ? '↑' : '↓' : '↕'} />
    </button>
  </th>
}
