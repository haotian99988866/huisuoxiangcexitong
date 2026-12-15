import { useEffect, useRef, useState } from 'react'
import { requestAdmin } from '../utils/admin'

const statusLabels = { unknown: '待确认', open: '营业中', paused: '暂停营业' }

function requestId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), value =>
    value.toString(16).padStart(2, '0')).join('')
}

export default function VenueStatusAdmin() {
  const [venues, setVenues] = useState([])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [confirmation, setConfirmation] = useState(null)
  const mounted = useRef(true)

  const load = async () => {
    setBusy(true)
    setError('')
    try {
      const result = await requestAdmin('admin_venue_status')
      if (mounted.current) setVenues(result.venues)
    } catch (failure) {
      if (mounted.current) setError(failure.message)
    } finally {
      if (mounted.current) setBusy(false)
    }
  }

  useEffect(() => {
    mounted.current = true
    load()
    return () => { mounted.current = false }
  }, [])

  const save = async () => {
    if (!confirmation || busy) return
    setBusy(true)
    setError('')
    setNotice('')
    try {
      await requestAdmin('admin_venue_status_save', {
        venue_id: confirmation.venue.id,
        status: confirmation.status,
        revision: confirmation.venue.revision,
        request_id: requestId(),
        confirmed: true,
      })
      if (!mounted.current) return
      setNotice(`${confirmation.venue.name}已设置为${statusLabels[confirmation.status]}。`)
      setConfirmation(null)
      await load()
    } catch (failure) {
      if (!mounted.current) return
      setConfirmation(null)
      setError(`${failure.message}。请刷新核对当前状态后再操作。`)
    } finally {
      if (mounted.current) setBusy(false)
    }
  }

  return <section className="venue-status-admin">
    <div className="admin-header">
      <h2>会所营业状态</h2>
      <button type="button" disabled={busy} onClick={load}>{busy ? '处理中…' : '刷新'}</button>
    </div>
    <p className="admin-hint">
      营业状态由管理员逐家设置，不根据出勤记录自动判断。暂停后客人端不显示过期出勤，并关闭预约和新订阅；人员档案、普通联系入口及已有订阅关系仍保留。
    </p>
    {error && <p className="admin-error" role="alert">{error}</p>}
    {notice && <p className="admin-notice" role="status">{notice}</p>}
    {!venues.length && !busy && !error && <p className="admin-hint">暂无可管理的会所。</p>}
    <div className="venue-status-list">
      {venues.map(venue => {
        const paused = venue.operational_status === 'paused'
        return <article className="venue-status-item" key={venue.id}>
          <div>
            <strong>{venue.name}</strong>
            <span className={`venue-status-badge${paused ? ' is-paused' : venue.operational_status === 'unknown' ? ' is-unknown' : ''}`}>
              {statusLabels[venue.operational_status] || '状态未知'}
            </span>
            <small>{venue.updated_at ? `最近更新：${venue.updated_at}` : '尚未手动调整'}</small>
          </div>
          <div className="venue-status-actions">
            {paused ? (
              <button type="button" disabled={busy} onClick={() => setConfirmation({ venue, status: 'open' })}>
                恢复营业
              </button>
            ) : venue.operational_status === 'unknown' ? (
              <>
                <button type="button" disabled={busy} onClick={() => setConfirmation({ venue, status: 'open' })}>
                  确认营业中
                </button>
                <button type="button" disabled={busy} onClick={() => setConfirmation({ venue, status: 'paused' })}>
                  设为暂停
                </button>
              </>
            ) : (
              <button type="button" disabled={busy} onClick={() => setConfirmation({ venue, status: 'paused' })}>
                设为暂停
              </button>
            )}
          </div>
        </article>
      })}
    </div>
    {confirmation && <div className="admin-confirm" role="group" aria-label="确认营业状态变更">
      <strong>确认{statusLabels[confirmation.status]}：{confirmation.venue.name}</strong>
      <p>{confirmation.status === 'paused'
        ? '客人端将停止展示过期出勤并关闭预约和新订阅；人员档案、普通联系入口及已有订阅关系仍保留。'
        : '客人端将按正常营业状态展示出勤、预约和新订阅入口；请确认该会所已恢复营业或目前正常营业。'}</p>
      <div className="admin-actions">
        <button type="button" disabled={busy} onClick={() => setConfirmation(null)}>取消</button>
        <button type="button" disabled={busy} onClick={save}>{busy ? '保存中…' : '确认并保存'}</button>
      </div>
    </div>}
  </section>
}
