import { useEffect, useRef, useState } from 'react'
import './ErrorNotice.css'

// A recovered request updates live state, but only the reader dismisses its notice.
export default function ErrorNotice({ message, children, className = 'alert error', reopen = 0 }) {
  const [notices, setNotices] = useState([])
  const nextId = useRef(0)
  useEffect(() => {
    if (message) setNotices(current => current.some(notice => notice.message === message) ? current
      : [...current, { id: ++nextId.current, message }])
  }, [message, reopen])
  return notices.map(notice => <div key={notice.id} className={`${className} error-notice`} role="alert">
    <div className="error-notice-content">{notice.message}{notice.message === message && children}</div>
    <button type="button" className="error-notice-close" aria-label="Dismiss error" title="Dismiss error"
      onClick={() => setNotices(current => current.filter(item => item.id !== notice.id))}>×</button>
  </div>)
}
