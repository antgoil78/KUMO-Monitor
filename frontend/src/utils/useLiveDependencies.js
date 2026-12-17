import { useCallback, useEffect, useRef, useState } from 'react'
import { configurationApi } from '../api.js'
import { DependencySession } from './dependencyCollaboration.js'

export default function useLiveDependencies(source, paused) {
  const session = useRef(null), pausedRef = useRef(paused), pointer = useRef(false)
  const [state, setState] = useState({ rows: [], loading: true })
  pausedRef.current = paused
  useEffect(() => {
    if (!source) return
    const editor = new DependencySession(configurationApi(source), snapshot => setState({ ...snapshot, source }))
    session.current = editor; setState({ ...editor.snapshot(), source })
    const canApply = () => !pausedRef.current && !pointer.current && document.visibilityState !== 'hidden'
      && !document.querySelector('.od-dialog, [role="dialog"], .om-action-options, .react-flow__node.dragging, .react-flow__node.resizing')
    const down = () => { pointer.current = true }
    const up = () => { pointer.current = false }
    let poll
    const schedule = () => {
      window.clearTimeout(poll)
      if (editor.alive) poll = window.setTimeout(refresh, Math.max(0, editor.syncRetryAt - Date.now()) || 3000)
    }
    const refresh = async () => {
      window.clearTimeout(poll)
      if (document.visibilityState !== 'hidden') await editor.refresh(canApply)
      schedule()
    }
    editor.refresh().then(schedule)
    const autosave = window.setInterval(() => { if (Date.now() - (editor.lastEdit || 0) >= 600) editor.flush(canApply) }, 300)
    window.addEventListener('pointerdown', down, true)
    window.addEventListener('pointerup', up, true)
    window.addEventListener('pointercancel', up, true)
    window.addEventListener('blur', up)
    window.addEventListener('online', refresh)
    document.addEventListener('visibilitychange', refresh)
    return () => {
      editor.alive = false; window.clearTimeout(poll); window.clearInterval(autosave)
      window.removeEventListener('pointerdown', down, true); window.removeEventListener('pointerup', up, true)
      window.removeEventListener('pointercancel', up, true); window.removeEventListener('blur', up)
      window.removeEventListener('online', refresh); document.removeEventListener('visibilitychange', refresh)
    }
  }, [source])
  return { ...(state.source === source ? state : { rows: [], loading: true }),
    setRows: useCallback(value => session.current?.setRows(value), []),
    layoutChanged: useCallback((...args) => session.current?.setLayout(...args), []),
    undo: () => session.current?.undo(),
    resolve: keepMine => session.current?.resolve(keepMine),
    refresh: () => session.current?.refresh(),
    retry: () => { const editor = session.current; if (editor) { editor.retryAt = 0; editor.syncRetryAt = 0; editor.refresh().then(() => editor.flush()) } }
  }
}
