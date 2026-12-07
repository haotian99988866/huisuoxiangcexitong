import { useEffect, useState } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import AccountHeader from '../components/AccountHeader'
import { LoadMore } from '../components/ContinuousList'
import { API_BASE_URL, bindBackButton, errorText, openTelegramLink } from '../utils/twa'
import { mediaUrl, tenantHeaders } from '../utils/tenant'
import { PhotoViewer } from './Announcements'
import './ChannelPosts.css'

const dateText = value => value && !Number.isNaN(new Date(value).getTime())
  ? new Date(value).toLocaleDateString('zh-CN', { year: 'numeric', month: '2-digit', day: '2-digit' }) : ''
const photoUrl = (photo, retry = 0) => mediaUrl(`${API_BASE_URL}${photo.url}?retry=${retry}`)

function PostPhoto({ photo, index, onOpen, cover = false }) {
  const [failed, setFailed] = useState(false)
  const [retry, setRetry] = useState(0)
  if (failed) return <div className="channel-post-photo-unavailable" role="status">
    图片正在准备或暂不可用{!cover && <button type="button" onClick={() => { setFailed(false); setRetry(value => value + 1) }}>重试</button>}
  </div>
  const image = <img src={photoUrl(photo, retry)} alt={cover ? '' : `内容图片 ${index + 1}`}
    loading="lazy" onError={() => setFailed(true)} />
  return cover ? <div className="channel-post-cover">{image}</div>
    : <button type="button" className="channel-post-photo" onClick={onOpen} aria-label={`查看图片 ${index + 1} 大图`}>{image}</button>
}

async function requestPosts(action, fields = {}) {
  const response = await fetch(`${API_BASE_URL}/webhook`, {
    method: 'POST', headers: { 'Content-Type': 'application/json', ...tenantHeaders() },
    body: JSON.stringify({ action, ...fields }), cache: 'no-store',
  })
  const result = await response.json()
  if (!response.ok) throw new Error(errorText(result))
  return result
}

export default function ChannelPosts() {
  const { id } = useParams()
  const navigate = useNavigate()
  const [items, setItems] = useState([])
  const [item, setItem] = useState(null)
  const [page, setPage] = useState(1)
  const [hasMore, setHasMore] = useState(false)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)
  const [viewer, setViewer] = useState(null)
  useEffect(() => bindBackButton(() => navigate(id ? '/channel-posts' : '/services')), [id, navigate])
  useEffect(() => {
    let active = true
    setViewer(null)
    setLoading(true)
    setError('')
    setItems([])
    setItem(null)
    setPage(1)
    requestPosts(id ? 'get_published_post' : 'get_published_posts', id ? { id } : { page: 1 })
      .then(data => {
        if (!active) return
        if (id) setItem(data)
        else { setItems(data.items); setHasMore(data.has_more) }
      })
      .catch(failure => { if (active) setError(failure.message) })
      .finally(() => { if (active) setLoading(false) })
    return () => { active = false }
  }, [id, attempt])
  const photos = item?.media?.filter(media => media.kind === 'photo') || []
  const hasVideos = item?.media?.some(media => media.kind === 'video')
  const loadMore = async () => {
    if (loading) return
    setLoading(true)
    setError('')
    try {
      const data = await requestPosts('get_published_posts', { page: page + 1 })
      setItems(previous => [...previous, ...data.items.filter(next => !previous.some(old => old.id === next.id))])
      setPage(data.page)
      setHasMore(data.has_more)
    } catch (failure) { setError(failure.message) }
    finally { setLoading(false) }
  }
  return <main className="channel-posts">
    <AccountHeader><header><Link to={id ? '/channel-posts' : '/services'} aria-label="返回">←</Link>
      <h1>内容专区</h1></header></AccountHeader>
    {error && (id || !items.length) && <div role="alert" className="channel-posts-state">{error}
      <button type="button" onClick={() => id || !items.length ? setAttempt(value => value + 1) : loadMore()}>重试</button></div>}
    {id ? item && <article className="channel-post-detail">
      <div className="channel-post-meta">
        {dateText(item.published_at) && <time dateTime={item.published_at}>{dateText(item.published_at)}</time>}
        <span>{item.media_count ? `${item.media_count} 个媒体` : '纯文字'}</span>
      </div>
      <h2>{item.title}</h2>{item.body && <p>{item.body}</p>}
      {photos.length > 0 && <div className="channel-post-photos">{photos.map((photo, index) =>
        <PostPhoto key={photo.id} photo={photo} index={index} onOpen={() => setViewer(index)} />)}</div>}
      {hasVideos && (item.channel_url
        ? <div className="channel-post-cta"><p>视频请在 Telegram 频道查看。</p>
          <button type="button" onClick={() => openTelegramLink(item.channel_url)}>去 Telegram 查看视频 ↗</button></div>
        : <p role="status" className="channel-post-pending">频道视频暂不可用，请稍后查看。</p>)}
      {viewer !== null && <PhotoViewer photos={photos} initialIndex={viewer} onClose={() => setViewer(null)} resolveImage={photoUrl} />}
      {item.media_count === 0 && item.channel_url &&
        <div className="channel-post-cta"><button type="button" onClick={() => openTelegramLink(item.channel_url)}>查看频道原帖 ↗</button></div>}
    </article> : <>
      {!loading && !items.length && !error && <div className="channel-posts-empty">
        <strong>这里暂时还没有内容</strong><p>发布新内容后，就可以在这里查看。</p>
        <Link to="/services">返回服务中心</Link>
      </div>}
      <div className="channel-post-list">{items.map(post => <Link key={post.id} to={`/channel-posts/${post.id}`}>
        {post.media?.find(media => media.kind === 'photo') &&
          <PostPhoto photo={post.media.find(media => media.kind === 'photo')} index={0} cover />}
        <div className="channel-post-meta">
          {dateText(post.published_at) && <time dateTime={post.published_at}>{dateText(post.published_at)}</time>}
          <span>{post.media_count ? `${post.media_count} 个媒体` : '纯文字'}</span>
        </div>
        <h2>{post.title}</h2><p>{post.body || '点击查看详情'}</p>
        <span className="channel-post-more">查看详情 →</span>
      </Link>)}</div>
      {items.length > 0 && <LoadMore hasMore={hasMore} busy={loading} error={error} onLoad={loadMore} />}
    </>}
    {loading && <p className="channel-posts-state" role="status">加载中…</p>}
  </main>
}
