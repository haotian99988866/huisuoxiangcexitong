import { useState } from 'react'
import { contactName } from '../utils/tenant'
import { openTelegramLink } from '../utils/twa'
import { shouldCopyBooking } from '../utils/booking'
import './CopyBooking.css'

export default function CopyBooking({ url, compact = false, label = null }) {
  const [failed, setFailed] = useState(false)
  const message = new URL(url).searchParams.get('text') || ''
  if (!message) return null
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(message)
      setFailed(false)
    } catch (error) {
      console.error('[Copy booking]', error)
      setFailed(true)
    }
  }
  return (
    <div className={`copy-contact${compact ? ' copy-contact-compact' : ''}`}>
      <button type="button" className="home-copy-booking copy-contact-button" onClick={() => {
        if (shouldCopyBooking(window.Telegram?.WebApp)) copy()
        openTelegramLink(url)
      }}>
        {label || `联系${contactName()}`}
      </button>
      {failed && <p role="alert">复制失败，请长按下方文字手动复制。</p>}
      {failed && <textarea aria-label="预约信息" readOnly value={message}
        style={{ boxSizing: 'border-box', width: '100%', height: '120px', fontSize: '16px', marginTop: '8px' }} />}
    </div>
  )
}
