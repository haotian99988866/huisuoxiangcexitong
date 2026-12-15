import ModuleIcon from '../ModuleIcon'
import CopyBooking from '../CopyBooking'
import LazyMedia from '../media/LazyMedia'
import ContactButton from '../media/ContactButton'
import { mediaUrl } from '../../utils/tenant'
import { API_BASE_URL } from '../../utils/twa'
import { groupKtvPriceLines } from '../../utils/ktvPricing'
import {
  attendanceHeadingRowStyle,
  attendanceInlineHeadingStyle,
  attendancePanelStyle,
  formatChannelMessageTime,
  ktvBookingUrl,
  ktvPriceLines,
  ktvVideoInfo,
  recentUpdateStyle,
} from '../../utils/venueHome'
import './KtvBoard.css'

export default function KtvBoard({
  selectedVenue,
  venuePaused = false,
  ktvVideo,
  setKtvVideo,
  closeKtvVideo,
}) {
  const priceSections = groupKtvPriceLines((selectedVenue.ktv_texts || []).flatMap(ktvPriceLines))
  return (
    <div className="ktv-board" style={{ ...attendancePanelStyle, marginBottom: '24px' }}>
      <div style={{ ...attendanceHeadingRowStyle, marginBottom: '12px' }}>
        <h3 style={attendanceInlineHeadingStyle}><ModuleIcon name="movies" />KTV包房视频</h3>
        <span style={recentUpdateStyle}>
          最近更新：{formatChannelMessageTime(selectedVenue.last_channel_message_at)}
        </span>
      </div>
      {(selectedVenue.ktv_videos || []).length > 0 ? (
        <div className="ktv-room-grid">
          {selectedVenue.ktv_videos.map(video => {
            const info = ktvVideoInfo(video)
            return (
            <div key={video.id} className="ktv-room-card">
              <div className="ktv-room-cover">
                <LazyMedia
                  as="video"
                  preload="metadata"
                  muted
                  playsInline
                  src={mediaUrl(`${API_BASE_URL}/ktv-videos/${video.id}#t=0.5`)}
                  style={{ width: '100%', height: '100%', objectFit: 'cover', pointerEvents: 'none' }}
                />
                <button type="button" className="ktv-room-play"
                  aria-label={`播放${info.hall}${video.room_number ? ` ${video.room_number}` : ''}视频`}
                  onClick={() => setKtvVideo(video)}>
                  {video.room_number && <span className="ktv-room-number">{video.room_number}</span>}
                  <span className="ktv-room-play-icon" aria-hidden="true">▶</span>
                  {info.type && <span className="ktv-room-type">{info.type}</span>}
                </button>
              </div>
              <div className="ktv-room-details">
                <div className="ktv-room-title">
                  {info.hall}{video.room_number ? ` ${video.room_number}` : ''}
                </div>
              </div>
            </div>
            )
          })}
        </div>
      ) : (
        <p style={{ margin: 0, color: '#888', fontSize: '13px' }}>暂无包房视频</p>
      )}
      {ktvVideo && (
        <div
          ref={node => {
            if (node && !document.fullscreenElement) {
              node.requestFullscreen?.().catch(() => {})
            }
          }}
          onClick={() => closeKtvVideo()}
          style={{
            position: 'fixed', inset: 0, zIndex: 1000, background: '#000',
            display: 'flex', flexDirection: 'column', justifyContent: 'center'
          }}
        >
          <button
            type="button"
            aria-label="关闭"
            onClick={event => { event.stopPropagation(); closeKtvVideo() }}
            style={{
              position: 'absolute',
              top: 'calc(var(--tg-safe-area-inset-top, 0px) + var(--tg-content-safe-area-inset-top, 0px) + 14px)',
              right: '14px', zIndex: 2,
              width: '44px', height: '44px', borderRadius: '50%', border: 0,
              background: 'rgba(0,0,0,0.6)', color: '#fff', fontSize: '22px', cursor: 'pointer'
            }}
          >
            ✕
          </button>
          <video
            autoPlay
            controls
            controlsList="nofullscreen"
            playsInline
            src={mediaUrl(`${API_BASE_URL}/ktv-videos/${ktvVideo.id}`)}
            onClick={event => event.stopPropagation()}
            style={{ width: '100%', maxHeight: '80vh', background: '#000' }}
          />
          <div
            onClick={event => event.stopPropagation()}
            className="ktv-player-actions"
          >
            {venuePaused
              ? <ContactButton title="名玺水汇KTV暂停营业期间的营业恢复时间" contactOnly label="联系咨询恢复时间" />
              : <CopyBooking key={ktvVideo.id} url={ktvBookingUrl(ktvVideo)} compact label="咨询此包房" />}
          </div>
        </div>
      )}
      {(selectedVenue.ktv_texts || []).length > 0 && (
        <div style={{ marginTop: '20px' }}>
          <h3 style={{ ...attendanceInlineHeadingStyle, marginBottom: '10px' }}><ModuleIcon name="recharge" />消费模式及价格</h3>
          <div className="ktv-pricing">
            {priceSections.intro.map((line, index) => <p className="ktv-pricing-intro" key={index}>{line}</p>)}
            {priceSections.groups.map(group => (
              <section className="ktv-price-group" key={group.title}>
                <h4>{group.title}</h4>
                {group.lines.map((line, index) => <p key={index}>{line}</p>)}
              </section>
            ))}
          </div>
        </div>
      )}
      <div className="ktv-consult">
        <ContactButton
          title={venuePaused
            ? '名玺水汇KTV暂停营业期间的恢复时间'
            : '名玺水汇KTV包房、消费价格及预订详情'}
          contactOnly
          label={venuePaused ? '联系咨询恢复时间' : '咨询价格 / 预订'}
        />
      </div>
    </div>
  )
}