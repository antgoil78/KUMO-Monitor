import { useEffect, useRef, useState } from 'react'
import { NodeResizeControl } from '@xyflow/react'
import Dialog from './DependencyDialog.jsx'
import ActionIcon from './ActionIcon.jsx'

export const noteColors = [
  { label: 'Green', value: '#53d397' }, { label: 'Yellow', value: '#e1b45d' },
  { label: 'Blue', value: '#7ba7e1' }, { label: 'Red', value: '#ff787c' }
]

export function noteNode({ id, position, width = 600, height = 380, text = '', color = '#7ba7e1' }) {
  return { id, type: 'note', position, width, height, style: { width, height }, zIndex: 0, dragHandle: '.dependency-note-heading',
    data: { text, color: noteColors.find(option => option.value === color.toLowerCase())?.value || '#7ba7e1' } }
}

export function readNotes(storageKey) {
  try {
    const stored = JSON.parse(window.localStorage.getItem(storageKey))
    if (!Array.isArray(stored)) return []
    return [...new Map(stored.filter(note => note && typeof note.id === 'string' && note.id.startsWith('note:') &&
      Number.isFinite(note.position?.x) && Number.isFinite(note.position?.y) && Number.isFinite(note.width) && note.width >= 240 &&
      Number.isFinite(note.height) && note.height >= 160 && typeof note.text === 'string' && typeof note.color === 'string' && /^#[\da-f]{6}$/i.test(note.color))
      .map(note => [note.id, noteNode(note)])).values()]
  } catch { return [] }
}

export function serializeNotes(nodes) {
  return JSON.stringify(nodes.filter(node => node.type === 'note').map(node => ({ id: node.id, position: node.position,
    width: node.width || node.style.width, height: node.height || node.style.height, text: node.data.text, color: node.data.color })))
}

export default function DependencyNote({ data, selected }) {
  return <div className="dependency-note" style={{ '--note-color': data.color }} onDoubleClickCapture={event => {
    event.stopPropagation(); if (!data.disabled) data.onEdit()
  }}>
    {selected && !data.disabled && <NodeResizeControl position="bottom-right" minWidth={240} minHeight={160} className="dependency-note-resize">
      <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" role="img" aria-label="Resize Note">
        <title>Drag to resize Note</title><path d="M5 19 19 5M11 19l8-8M17 19l2-2" />
      </svg>
    </NodeResizeControl>}
    <div className="dependency-note-heading" title="Drag this bar to move the Note">
      <span><svg width="12" height="18" viewBox="0 0 12 18" fill="currentColor" aria-hidden="true"><circle cx="3" cy="4" r="1.3" /><circle cx="9" cy="4" r="1.3" /><circle cx="3" cy="9" r="1.3" /><circle cx="9" cy="9" r="1.3" /><circle cx="3" cy="14" r="1.3" /><circle cx="9" cy="14" r="1.3" /></svg>Drag to move</span>
      <div className="dependency-note-actions nodrag nowheel" onKeyDown={event => event.stopPropagation()}>
        <button type="button" aria-label="Edit Note" title="Edit Note" disabled={data.disabled} onClick={data.onEdit}><ActionIcon name="edit" /></button>
        <button type="button" aria-label="Delete Note" title="Delete Note" disabled={data.disabled} onClick={data.onRemove}><ActionIcon name="trash" /></button>
      </div>
    </div>
    <div className="dependency-note-text nodrag nowheel" title={data.text}>{data.text || 'Note'}</div>
  </div>
}

export function NoteDialog({ note, onClose, onSave }) {
  const [text, setText] = useState(note?.data.text || '')
  const [color, setColor] = useState(note?.data.color || '#7ba7e1')
  const input = useRef(null)
  useEffect(() => { input.current?.focus({ preventScroll: true }) }, [])
  return <Dialog title={note ? 'Edit Note' : 'Add Note'} onClose={onClose}>
    <form onSubmit={event => { event.preventDefault(); if (text.trim()) onSave({ text: text.trim(), color }) }}>
      <label className="dependency-note-field">Text<textarea ref={input} aria-label="Note text" rows={4} required value={text} onChange={event => setText(event.target.value)} placeholder="Describe this group of workflows…" /></label>
      <fieldset className="dependency-note-palette"><legend>Color</legend>{noteColors.map(option => <label key={option.value} style={{ '--note-color': option.value }}>
        <input type="radio" name="note-color" value={option.value} checked={color === option.value} onChange={() => setColor(option.value)} />{option.label}
      </label>)}</fieldset>
      <div className="od-dialog-actions"><button className="button" type="button" onClick={onClose}>Cancel</button><button className="button primary" type="submit" disabled={!text.trim()}>{note ? 'Save Note' : 'Add Note'}</button></div>
    </form>
  </Dialog>
}
