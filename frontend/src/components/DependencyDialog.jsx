import { useEffect, useLayoutEffect, useRef } from 'react'

export default function DependencyDialog({ title, onClose, children }) {
  const ref = useRef(null)
  const close = useRef(onClose)
  useLayoutEffect(() => { close.current = onClose }, [onClose])
  useEffect(() => {
    const previous = document.activeElement
    const element = ref.current
    const focusable = () => [...element.querySelectorAll('button, input, select, textarea')].filter(item => !item.disabled)
    focusable()[0]?.focus()
    function onKey(event) {
      if (event.key === 'Escape') close.current()
      if (event.key === 'Tab') {
        const items = focusable(), first = items[0], last = items.at(-1)
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus() }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus() }
      }
    }
    element.addEventListener('keydown', onKey)
    return () => { element.removeEventListener('keydown', onKey); if (previous?.isConnected) previous.focus({ preventScroll: true }) }
  }, [])
  return <div className="od-backdrop" onMouseDown={event => event.target === event.currentTarget && onClose()}><div ref={ref} className="od-dialog" role="dialog" aria-modal="true" aria-label={title}><div className="od-dialog-heading"><h2>{title}</h2><button className="button" type="button" aria-label="Close dialog" onClick={onClose}>×</button></div>{children}</div></div>
}
