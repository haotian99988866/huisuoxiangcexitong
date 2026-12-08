import { useEffect, useRef, useState } from 'react'
import { API_BASE_URL } from '../utils/twa'
import { contactName, mediaUrl, tenantHeaders } from '../utils/tenant'
import MusicDialog from './MusicDialog'
import CopyBooking from './CopyBooking'
import { bookingUrl } from '../utils/booking'
import useCustomerSubscriptions from '../utils/useCustomerSubscriptions'
import { SubscriptionControl, SubscriptionDetails, SubscriptionFeedback } from './CustomerDutyControls'
import LazyMedia from './media/LazyMedia'
import PhotoSkeleton from './media/PhotoSkeleton'
import NoticeCard from './media/NoticeCard'
import { deliveryAttendanceNotice } from '../utils/attendanceNotice'
import { formatChannelMessageTime } from '../utils/venueHome'
import { findArchivePerson } from '../utils/deliveryArchiveLink'
import './StaffGallery.css'

export default function DeliveryArchive({ venue, photoFirst = false, attendanceOnly = false, onBrowseAlbum, openPersonId }) {
  const [data, setData] = useState(null)
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)
  const [selected, setSelected] = useState(null)
  const [mediaIndex, setMediaIndex] = useState(0)
  const touchStart = useRef(null)
  const openedPerson = useRef(null)
  const subscription = useCustomerSubscriptions(venue.id, null, { delivery: true })
  const dutyLabel = person => {
    if (person.provisional) return '待关联档案'
    const state = subscription.states?.[person.id]
    return state ? state.published_at ? '今晚出勤' : state.shift === '晚班' ? '本班未见照片' : '外送仅晚班'
      : person.attendance_overlay || (person.on_duty ? '今晚出勤' : '出勤记录待确认')
  }
  const shortOverlay = person => {
    const label = dutyLabel(person)
    if (label === '今晚出勤') return '本班'
    if (label === '外送仅晚班') return '仅晚班'
    if (label === '本班未见照片') return '待更新'
    return label
  }
  const contact = selected ? bookingUrl({
    title: `你好，我想预约${venue.categoryLabel || venue.name}`,
    details: [selected.provisional ? '新发布照片（待关联档案）' : `档案 #${selected.id}`],
    links: selected.media.map(item =>
      new URL(mediaUrl(`${API_BASE_URL}/delivery-media/${item.id}`), window.location.origin).href),
  }) : ''
  useEffect(() => {
    setData(null)
    setSelected(null)
  }, [venue.id, venue.categoryKey])
  useEffect(() => {
    const controller = new AbortController()
    let active = true
    const timeout = setTimeout(() => controller.abort(), 20000)
    setError('')
    fetch(`${API_BASE_URL}/webhook`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...tenantHeaders() },
      body: JSON.stringify({
        action: 'get_delivery_archive', venue_id: venue.id,
      }),
      cache: 'no-store', signal: controller.signal,
    }).then(async response => {
      const result = await response.json()
      if (!response.ok) throw new Error(result.error || '外送人员档案读取失败')
      if (active) setData(result)
    }).catch(failure => {
      if (!active) return
      console.error('[Delivery archive]', failure)
      setError(failure.name === 'AbortError' ? '读取超时，请重试' : failure.message)
    }).finally(() => clearTimeout(timeout))
    return () => { active = false; controller.abort(); clearTimeout(timeout) }
  }, [venue.id, venue.categoryKey, attempt])
  useEffect(() => {
    const timer = setInterval(() => {
      if (document.visibilityState === 'visible' && !selected) setAttempt(value => value + 1)
    }, 60000)
    return () => clearInterval(timer)
  }, [selected])
  const deepPerson = data && !attendanceOnly && openPersonId
    ? findArchivePerson(data.people, openPersonId) : null
  useEffect(() => {
    if (!deepPerson || openedPerson.current === openPersonId) return
    openedPerson.current = openPersonId
    setMediaIndex(0)
    setSelected(deepPerson)
  }, [deepPerson, openPersonId])
  const people = [
    ...(data?.people || []),
    ...(attendanceOnly ? data?.provisional || [] : []),
  ].filter(person => !attendanceOnly || person.on_duty)
  const pageMedia = selected ? photoFirst ? selected.media.slice(mediaIndex, mediaIndex + 1) : selected.media : []
  const move = direction => setMediaIndex(index => (index + direction + selected.media.length) % selected.media.length)
  const emptyMessage = attendanceOnly
    ? data?.shift === '白班'
      ? `西港外送仅展示晚班出勤。白班请联系${contactName()}，或先浏览技师档案。`
      : '当前没有可展示的晚班出勤档案，可先浏览技师档案。'
    : '暂无可展示的人员档案。'
  const attendanceNotice = data && deliveryAttendanceNotice({
    photoFirst, attendanceOnly, visibleCount: people.length, shift: data.shift,
  })
  return <section className={`staff-gallery${photoFirst ? ' mingxi-photo-gallery delivery-photo-gallery' : ''}`} aria-label={photoFirst ? attendanceOnly ? '外送出勤照片' : '外送人员相册' : '外送人员档案'}>
    <div className="staff-heading">
      <h2>{photoFirst ? <>{attendanceOnly ? data?.shift || venue.current_shift || '晚班' : '相册'}
        {data && <span className="mingxi-personnel-count"> · {people.length}张卡片</span>}</> : '人员档案'}</h2>
      {photoFirst && <span className="staff-heading-note">{attendanceOnly ? '仅晚班 · 发布非实时在岗' : '点击照片查看相册'}</span>}
      <button type="button" onClick={() => setAttempt(value => value + 1)}>刷新</button>
    </div>
    {error && <p role="alert" className="membership-error">{error}</p>}
    {data && openPersonId && !attendanceOnly && !deepPerson
      && <p role="status" className="staff-meta">该档案当前不可展示，可浏览其他公开档案。</p>}
    {!data && !error && <PhotoSkeleton count={photoFirst ? 6 : 4} columns={photoFirst ? 3 : 2} label="正在读取人员档案…" />}
    {data && <>
      {!photoFirst && <>
      <p className="staff-meta">全部人员 · {data.people.length} 份档案 · {data.shift_date} {data.shift}。
        未见照片不代表实际缺勤。</p>
      <p className="staff-meta">{subscription.authenticated
        ? '可订阅未出勤档案，默认30天，每个晚班新发布出勤时私信提醒一次，可随时取消。'
        : '请从 Telegram 主入口打开，才能订阅出勤提醒。'}</p>
      <SubscriptionFeedback subscription={subscription} />
      </>}
      {!people.length && (attendanceNotice ? (
        <NoticeCard icon={data.shift === '白班' ? 'daylight' : 'waiting'} title={attendanceNotice.title} contactOnly
          updatedAt={formatChannelMessageTime(venue.last_channel_message_at)}>
          {attendanceNotice.description}<br />如需了解详情请直接联系{contactName()}。
        </NoticeCard>
      ) : attendanceOnly && onBrowseAlbum ? (
        <div className="staff-empty-cta" role="status">
          <p>{emptyMessage}</p>
          <button type="button" onClick={onBrowseAlbum}>查看技师档案</button>
        </div>
      ) : <p className="staff-meta">{emptyMessage}</p>)}
      <div className="staff-grid">
        {people.map(person => {
          const cover = person.media.find(item => item.type === 'photo')
          return <article className="staff-card" key={person.id}>
            <button type="button" className="staff-open" onClick={() => {
              setSelected(person)
              setMediaIndex(0)
            }}>
              <div className="staff-cover">
                {cover
                  ? <LazyMedia alt={`档案 #${person.id}`}
                    src={mediaUrl(`${API_BASE_URL}/delivery-media/${cover.id}?thumb=1`)} />
                  : <span>视频档案 · 点击查看</span>}
                <span className={`staff-attendance-overlay${dutyLabel(person) === '今晚出勤' ? ' is-on-duty' : ''}`}>
                  {photoFirst ? shortOverlay(person) : dutyLabel(person)}
                </span>
              </div>
              <div className="staff-card-info">
                <strong>{person.provisional ? '新发布 · 待归档' : `档案 #${person.id}`}</strong>
                {photoFirst && <span className="mingxi-staff-price">价格请咨询</span>}
                {!photoFirst && <small>{person.media.length} 条照片/视频</small>}
              </div>
            </button>
            {!photoFirst && !person.provisional && <SubscriptionControl id={person.id} onDuty={person.on_duty} subscription={subscription} />}
          </article>
        })}
      </div>
      {selected && <MusicDialog title={`${venue.categoryLabel || venue.name} · ${selected.provisional ? '待关联档案' : `档案 #${selected.id}`}`} className={`account-sheet staff-sheet${photoFirst ? ' mingxi-photo-sheet' : ''}`}
        scrollBody onClose={() => setSelected(null)}
        footer={<><div className="staff-customer-actions">
          <SubscriptionFeedback subscription={subscription} />
        </div><CopyBooking key={selected.id} url={contact} /></>}>
        {selected.description && <p className="staff-meta" style={{ whiteSpace: 'pre-wrap' }}>{selected.description}</p>}
        <div className="staff-detail-media">
        {pageMedia.map(item => <div key={item.id} className={photoFirst ? 'mingxi-detail-hero' : undefined}
          onTouchStart={event => { touchStart.current = item.type === 'video' ? null : event.touches[0]?.clientX ?? null }}
          onTouchEnd={event => {
            if (photoFirst && selected.media.length > 1 && touchStart.current !== null) {
              const distance = (event.changedTouches[0]?.clientX ?? touchStart.current) - touchStart.current
              if (Math.abs(distance) >= 60) move(distance > 0 ? -1 : 1)
            }
            touchStart.current = null
          }}
          onTouchCancel={() => { touchStart.current = null }}>
          {item.type === 'video'
            ? <LazyMedia as="video" className="staff-detail-photo" controls playsInline preload="metadata"
              src={mediaUrl(`${API_BASE_URL}/delivery-media/${item.id}`)} />
            : <LazyMedia className="staff-detail-photo" alt={`档案 #${selected.id}`}
              src={mediaUrl(`${API_BASE_URL}/delivery-media/${item.id}`)} />}
          {photoFirst && selected.media.length > 1 && <span className="mingxi-detail-count">{mediaIndex + 1}/{selected.media.length}</span>}
        </div>)}
        {photoFirst && selected.media.length > 1 && <div className="staff-pages">
          <button type="button" onClick={() => move(-1)}>上一张</button>
          <span>{mediaIndex + 1} / {selected.media.length}</span>
          <button type="button" onClick={() => move(1)}>下一张</button>
        </div>}
        </div>
        <div className="staff-detail-summary">
          <p className="staff-detail-duty">{dutyLabel(selected)}</p>
          <p className="staff-meta">价格请咨询 · 发布不代表实时在岗，实际请联系核实。</p>
        </div>
        <SubscriptionDetails id={selected.id} onDuty={selected.on_duty} subscription={subscription} delivery />
      </MusicDialog>}
    </>}
  </section>
}
