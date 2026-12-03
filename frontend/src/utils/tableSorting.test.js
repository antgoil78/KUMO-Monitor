import assert from 'node:assert/strict'
import test from 'node:test'
import { dateSortValue, durationSortValue, nextTableSort, sortTableRows } from './tableSorting.js'

const sorted = (rows, key = 'value', direction = 'asc') => sortTableRows(rows, { key, direction }, (row, field) => row[field], row => row.name).map(row => row.name)

test('workflow names use natural, case-insensitive ordering with stable ties', () => {
  const rows = ['WF10', 'WF2', 'alpha', 'ALPHA'].map(name => Object.freeze({ name }))
  Object.freeze(rows)
  assert.deepEqual(sorted(rows, 'name'), ['alpha', 'ALPHA', 'WF2', 'WF10'])
  assert.deepEqual(sorted(rows, 'name', 'desc'), ['WF10', 'WF2', 'alpha', 'ALPHA'])
  assert.deepEqual(rows.map(row => row.name), ['WF10', 'WF2', 'alpha', 'ALPHA'])
})

test('numeric values sort numerically and absent values stay last in both directions', () => {
  const rows = [{ name: 'empty', value: null }, { name: 'long', value: 1000 }, { name: 'short', value: 20 }, { name: 'invalid', value: NaN }]
  assert.deepEqual(sorted(rows), ['short', 'long', 'empty', 'invalid'])
  assert.deepEqual(sorted(rows, 'value', 'desc'), ['long', 'short', 'empty', 'invalid'])
})

test('equal values use workflow name as a stable tiebreaker in either direction', () => {
  const rows = [{ name: 'WF10', value: 'STARTED' }, { name: 'WF2', value: 'STARTED' }]
  assert.deepEqual(sorted(rows), ['WF2', 'WF10'])
  assert.deepEqual(sorted(rows, 'value', 'desc'), ['WF2', 'WF10'])
})

test('date values compare calendar dates across days and time zone offsets', () => {
  const rows = [{ name: 'earlier', value: dateSortValue('2026-12-02T23:59:00Z') }, { name: 'later', value: dateSortValue('2026-12-03T01:01:00+01:00') }]
  assert.deepEqual(sorted(rows), ['earlier', 'later'])
  assert.equal(dateSortValue('invalid'), null)
  assert.equal(dateSortValue(null), null)
})

test('durations use elapsed time, support active runs, and retain zero durations', () => {
  const start = '2026-12-03T00:00:00Z'
  const now = Date.parse(start) + 60_000
  assert.equal(durationSortValue({ start, end: start, status: 'SUCCESS' }, now), 0)
  assert.equal(durationSortValue({ start, status: 'RUNNING' }, now), 60_000)
  assert.equal(durationSortValue({ start, status: 'SUCCESS' }, now), null)
  assert.equal(durationSortValue({ start: 'invalid', status: 'RUNNING' }, now), null)
})

test('multiple dependency values compare without mutating their stored order', () => {
  const rows = [{ name: 'mixed', value: Object.freeze(['Accept', 'Reject']) }, { name: 'single', value: Object.freeze(['Reject']) }, { name: 'no parents', value: [null, ''] }]
  assert.deepEqual(sorted(rows), ['mixed', 'single', 'no parents'])
  assert.deepEqual(sorted(rows, 'value', 'desc'), ['single', 'mixed', 'no parents'])
  assert.deepEqual(rows[0].value, ['Accept', 'Reject'])
})

test('a new column starts ascending and repeated clicks toggle direction', () => {
  const initial = { key: 'name', direction: 'asc' }
  assert.deepEqual(nextTableSort(initial, 'name'), { key: 'name', direction: 'desc' })
  assert.deepEqual(nextTableSort(initial, 'duration'), { key: 'duration', direction: 'asc' })
})
