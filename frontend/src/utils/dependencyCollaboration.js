import { dependencyRequestRows, validateConfiguration } from './orchestrationDependencies.js'

export const same = (left, right) => JSON.stringify(left, sorted) === JSON.stringify(right, sorted)
const sorted = (_key, value) => object(value) ? Object.fromEntries(Object.keys(value).sort().map(key => [key, value[key]])) : value
const copy = value => value === undefined ? undefined : structuredClone(value)
const object = value => value !== null && typeof value === 'object' && !Array.isArray(value)
const fields = ['parentId', 'trigger', 'success', 'warning', 'error', 'sql', 'allow', 'parentMustBeNewer']
const index = values => Object.fromEntries((values || []).map(({ id, ...value }) => [id, value]))
const entries = values => Object.entries(values || {}).map(([id, value]) => ({ id, ...value }))
const canvas = value => ({ positions: value.positions || {}, notes: index(value.notes) })
const layoutDocument = value => ({ ...canvas(value), views: Object.fromEntries((value.views || []).map(view => [view.id,
  { name: view.name, workflowIds: Object.fromEntries(view.workflowIds.map(id => [id, true])), ...canvas(view) }])) })
const canvasValue = value => ({ positions: value.positions, notes: entries(value.notes) })
const layoutValue = value => ({ ...canvasValue(value), views: Object.entries(value.views).map(([id, view]) =>
  ({ id, name: view.name, workflowIds: Object.keys(view.workflowIds), ...canvasValue(view) })) })

export function dependencyDocument(rows, layout) {
  const workflows = {}
  for (const row of rows.filter(row => !row.jobId)) {
    ;(workflows[row.workflowId] ||= []).push(Object.fromEntries(fields.map(field => [field, row[field]])))
  }
  for (const rules of Object.values(workflows)) rules.sort((a, b) => String(a.parentId || '').localeCompare(String(b.parentId || '')))
  return { workflows, layout: layoutDocument(layout) }
}

export function documentRows(document, catalog, ruleIds = new Map()) {
  const rows = [], seen = new Set()
  for (const row of catalog.rows) {
    if (row.jobId) { rows.push(row); continue }
    if (seen.has(row.workflowId)) continue
    seen.add(row.workflowId)
    const existing = catalog.rows.filter(item => !item.jobId && item.workflowId === row.workflowId)
    for (const [i, rule] of (document.workflows[row.workflowId] || []).entries()) {
      const key = `${row.workflowId}:${rule.parentId}`
      const previousId = existing.find(item => item.parentId === rule.parentId && item.id !== row.workflowId)?.id || ruleIds.get(key)
      // Adding a parent can move the old primary rule into a secondary slot.
      // The workflow ID stays reserved for the first rule, never both rules.
      const id = i === 0 ? row.workflowId : previousId && previousId !== row.workflowId ? previousId : globalThis.crypto.randomUUID()
      if (i > 0) ruleIds.set(key, id)
      rows.push({ ...row, ...rule, id })
    }
  }
  return dependencyRequestRows(rows)
}

// Maps identify notes and worksheets; a workflow's parent rules and a gesture's
// x/y position are indivisible. Array ordering never identifies a shared object.
export function changes(before, after, path = [], ancestors = []) {
  if (same(before, after)) return []
  if (object(before) && object(after) && path.at(-1) !== 'position' && path.at(-2) !== 'positions') {
    const parents = path.length ? [...ancestors, { path, before: copy(before), after: copy(after) }] : ancestors
    return [...new Set([...Object.keys(before), ...Object.keys(after)])].flatMap(key => changes(before[key], after[key], [...path, key], parents))
  }
  return [{ path, before: copy(before), after: copy(after), ancestors }]
}
const at = (value, path) => path.reduce((current, key) => current?.[key], value)
function put(value, path, next) {
  const parent = path.slice(0, -1).reduce((current, key) => current[key] ||= {}, value)
  if (next === undefined) delete parent[path.at(-1)]
  else parent[path.at(-1)] = copy(next)
}
export function applyChanges(current, edits) {
  const value = copy(current), conflicts = []
  for (let edit of edits) {
    const missing = edit.ancestors?.find(parent => !object(at(value, parent.path)))
    if (missing) edit = missing
    if (!same(at(value, edit.path), edit.before) && !same(at(value, edit.path), edit.after)) conflicts.push(edit)
    put(value, edit.path, edit.after)
  }
  return { value, conflicts }
}
function defaults(layout, baseline) {
  layout.positions = { ...baseline?.positions, ...layout.positions }
  for (const [id, view] of Object.entries(layout.views)) view.positions = { ...baseline?.views?.[id]?.positions, ...view.positions }
  return layout
}

export class DependencySession {
  constructor(api, notify = () => {}) {
    this.api = api; this.notify = notify; this.history = []; this.ruleIds = new Map(); this.loading = true; this.saving = false
    this.error = ''; this.syncError = ''; this.conflicts = []; this.layoutVersion = 0; this.alive = true
    this.syncFailures = 0; this.syncRetryAt = 0
  }
  emit() { if (this.alive) this.notify(this.snapshot()) }
  snapshot() {
    return { catalog: this.catalog, rows: this.doc ? documentRows(this.doc, this.catalog, this.ruleIds) : [],
      layout: this.doc ? copy(layoutValue(this.doc.layout)) : null, layoutVersion: this.layoutVersion,
      revision: this.catalog?.revision, layoutRevision: this.visual?.revision, rulesDirty: !!this.base && !same(this.base.workflows, this.doc.workflows), loading: this.loading, saving: this.saving,
      dirty: !!this.base && (!same(this.base, this.doc) || !!this.persistPositions), error: this.error, syncError: this.syncError,
      conflictUsers: [...new Set(this.conflicts.map(edit => edit.path[0] === 'layout' ? this.visual?.updated_by
        : this.catalog?.revisions?.[0]?.changed_by || this.catalog?.updated_by || this.catalog?.workflows?.find(row => String(row.WORKFLOW_ID) === edit.path[1])?.UPDATED_BY).filter(Boolean))],
      conflicts: this.conflicts.length, canUndo: this.history.length > 0 }
  }
  receive(catalog, visual) {
    const next = dependencyDocument(catalog.rows, visual.layout)
    next.layout = defaults(next.layout, this.positionDefaults)
    const pending = this.base ? changes(this.base, this.doc) : []
    const merged = applyChanges(next, pending)
    const layoutChanged = !!this.doc && !same(this.doc.layout, merged.value.layout)
    this.catalog = catalog; this.visual = visual; this.base = next; this.doc = merged.value
    this.conflicts = merged.conflicts
    this.syncFailures = 0; this.syncRetryAt = 0; this.syncError = ''
    if (layoutChanged) this.layoutVersion++
  }
  async refresh(canApply = () => true) {
    if (this.inFlight || !canApply() || this.conflicts.length || Date.now() < this.syncRetryAt) return
    this.inFlight = true
    try {
      const [catalog, visual] = await Promise.all([this.api.orchestrationConfiguration(), this.api.dependencyLayout()])
      if (!this.alive || !canApply()) return
      this.receive(catalog, visual); this.loading = false
    } catch (error) {
      if (this.alive) {
        // The initial failure gets five silent retries, three seconds apart.
        this.syncFailures++; this.syncRetryAt = Date.now() + 3000
        if (this.syncFailures > 5) this.syncError = error.message
        this.loading = !this.catalog && this.syncFailures <= 5
      }
    }
    finally { this.inFlight = false; this.emit() }
  }
  edit(next, label) {
    const edits = changes(this.doc, next)
    if (!edits.length) return
    this.history = [...this.history.slice(-49), { edits, label }]
    this.doc = next; this.lastEdit = Date.now(); this.error = ''; this.emit()
  }
  setRows(update) {
    const rows = documentRows(this.doc, this.catalog, this.ruleIds)
    this.edit({ ...this.doc, workflows: dependencyDocument(typeof update === 'function' ? update(rows) : update, layoutValue(this.doc.layout)).workflows }, 'connection')
  }
  setLayout(value, first = false, baseline = null) {
    if (!this.doc) return
    const layout = layoutDocument(value)
    if (first && !baseline) {
      // Initial automatic positioning is a display baseline, not a user edit.
      this.positionDefaults = copy(layout)
      this.base.layout = copy(layout); this.doc.layout = copy(layout); this.emit(); return
    }
    if (baseline) { this.base.layout = layoutDocument(baseline); this.positionDefaults = copy(this.base.layout) }
    this.edit({ ...this.doc, layout }, 'layout')
  }
  undo() {
    const item = this.history.at(-1)
    if (!item || this.saving || this.conflicts.length) return
    const reverse = edit => ({ ...edit, before: edit.after, after: edit.before, ancestors: edit.ancestors?.map(reverse) })
    const inverse = item.edits.map(reverse)
    const result = applyChanges(this.doc, inverse)
    this.history.pop(); this.doc = result.value; this.conflicts = result.conflicts
    if (inverse.some(edit => edit.path[0] === 'layout')) this.layoutVersion++
    this.lastEdit = Date.now(); this.retryAt = 0; this.error = ''; this.emit()
  }
  resolve(keepMine) {
    if (!keepMine) {
      for (const edit of this.conflicts) put(this.doc, edit.path, at(this.base, edit.path))
      const overlaps = (a, b) => a.slice(0, Math.min(a.length, b.length)).every((key, i) => key === b[i])
      this.history = this.history.filter(item => !item.edits.some(edit => this.conflicts.some(conflict => overlaps(edit.path, conflict.path))))
    }
    this.conflicts = []; this.error = ''; this.retryAt = 0; this.layoutVersion++; this.emit()
  }
  async flush(canApply = () => true) {
    if (!this.base || this.inFlight || this.saving || this.conflicts.length || (same(this.base, this.doc) && !this.persistPositions) || !canApply() || Date.now() < (this.retryAt || 0)) return
    const problems = same(this.base.workflows, this.doc.workflows) ? [] : validateConfiguration(documentRows(this.doc, this.catalog, this.ruleIds))
    if (problems.length) { this.error = problems[0].message; this.emit(); return }
    this.inFlight = true; this.saving = true; this.error = ''; this.emit()
    try {
      // Rebase before writing, and retain the API's revision check for the race
      // between this read and each write. Failed/partial saves remain pending.
      const [catalog, visual] = await Promise.all([this.api.orchestrationConfiguration(), this.api.dependencyLayout()])
      if (!this.alive) return
      this.receive(catalog, visual)
      if (this.conflicts.length) return
      if (!same(this.base.workflows, this.doc.workflows)) {
        const result = await this.api.saveOrchestrationConfiguration({ rows: documentRows(this.doc, this.catalog, this.ruleIds), revision: this.catalog.revision })
        if (!this.alive) return
        this.catalog = result
        this.base.workflows = dependencyDocument(result.rows, this.visual.layout).workflows
        this.doc.workflows = copy(this.base.workflows)
        this.persistPositions ||= !same(layoutDocument(this.visual.layout), this.doc.layout)
      }
      if (!same(this.base.layout, this.doc.layout) || this.persistPositions) {
        const result = await this.api.saveDependencyLayout({ layout: layoutValue(this.doc.layout), revision: this.visual.revision })
        if (!this.alive) return
        this.visual = result; this.base.layout = defaults(layoutDocument(result.layout), this.positionDefaults)
        this.doc.layout = copy(this.base.layout); this.persistPositions = false
      }
      this.syncError = ''; this.races = 0
    } catch (error) {
      if (this.alive) {
        this.races = error.status === 409 ? (this.races || 0) + 1 : 0
        this.error = error.status === 409 ? this.races > 3 ? 'The shared configuration keeps changing. Retrying shortly.' : '' : error.message
        this.retryAt = Date.now() + (this.error ? 5000 : 0)
      }
      // A revision race is retried against the latest snapshot on the next tick.
    } finally { this.inFlight = false; this.saving = false; this.emit() }
  }
}
