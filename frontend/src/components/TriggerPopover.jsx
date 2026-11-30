import { useEffect, useId, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import ActionIcon from './ActionIcon.jsx'
import './TriggerPopover.css'

export default function TriggerPopover({ name, summary, icon = 'dag', children }) {
  const id = useId()
  const trigger = useRef(null), popup = useRef(null), closeTimer = useRef(null)
  const [position, setPosition] = useState(null)
  const cancelClose = () => window.clearTimeout(closeTimer.current)
  function show() {
    cancelClose()
    const box = trigger.current.getBoundingClientRect()
    const width = Math.min(360, window.innerWidth - 24)
    const below = window.innerHeight - box.bottom - 18, above = box.top - 18
    const upwards = below < 220 && above > below
    setPosition({ width, left: Math.max(12, Math.min(box.right - width, window.innerWidth - width - 12)),
      maxHeight: Math.min(420, Math.max(64, upwards ? above : below)),
      ...(upwards ? { bottom: window.innerHeight - box.top + 6 } : { top: box.bottom + 6 }) })
  }
  function leave() {
    cancelClose()
    if (document.activeElement === trigger.current) return
    closeTimer.current = window.setTimeout(() => setPosition(null), 150)
  }
  useEffect(() => () => window.clearTimeout(closeTimer.current), [])
  useEffect(() => {
    if (!position) return undefined
    const close = () => { window.clearTimeout(closeTimer.current); setPosition(null) }
    const keydown = event => { if (event.key === 'Escape') close() }
    const outside = event => { if (!trigger.current?.contains(event.target) && !popup.current?.contains(event.target)) close() }
    const scroll = event => { if (!popup.current?.contains(event.target)) close() }
    document.addEventListener('keydown', keydown)
    document.addEventListener('pointerdown', outside)
    window.addEventListener('scroll', scroll, true)
    window.addEventListener('resize', close)
    return () => {
      document.removeEventListener('keydown', keydown)
      document.removeEventListener('pointerdown', outside)
      window.removeEventListener('scroll', scroll, true)
      window.removeEventListener('resize', close)
    }
  }, [position])
  return <>
    <button type="button" className="om-trigger-summary" ref={trigger} aria-label={`Configured triggers for ${name}`}
      aria-describedby={position ? id : undefined} onMouseEnter={show} onMouseLeave={leave} onFocus={show}
      onBlur={() => setPosition(null)} onClick={show}>
      <ActionIcon name={icon} /><span>{summary}</span><span className="om-trigger-info" aria-hidden="true">ⓘ</span>
    </button>
    {position && createPortal(<div id={id} ref={popup} role="tooltip" className="om-trigger-popup" style={position}
      onMouseEnter={cancelClose} onMouseLeave={leave}>
      <div className="om-trigger-popup-header"><ActionIcon name={icon} /><div><span>Configured triggers</span><strong>{name}</strong></div></div>
      <div className="om-trigger-popup-body">{children}</div>
    </div>, document.body)}
  </>
}
