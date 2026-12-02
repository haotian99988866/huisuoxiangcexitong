import { useEffect, useState } from 'react'
import { Link, useLocation, useNavigate } from 'react-router-dom'
import AccountHeader from '../components/AccountHeader'
import { LoadMore } from '../components/ContinuousList'
import { PhotoViewer } from './Announcements'
import { Cover, durationText } from './MovieList'
import { API_BASE_URL, bindBackButton, errorText, openTelegramLink } from '../utils/twa'
import { mediaUrl, tenantHeaders } from '../utils/tenant'
import { rememberModuleScroll, useModuleScroll, useModuleState } from '../utils/moduleState'
import usePagedCatalog from '../utils/usePagedCatalog'
import { modelMediaPath, modelPhotoId, requestModelPhoto } from '../utils/modelPhotos'
import './MovieList.css'
import './ModelPhotos.css'

const itemKey = item => item.id
const photoSrc = (item, retry = 0) => mediaUrl(modelMediaPath(API_BASE_URL, item.url, retry))
const mediaSrc = path => mediaUrl(modelMediaPath(API_BASE_URL, path))
const counts = item => `${item.photo_count} 张照片 · ${item.video_count} 个视频`

export default function ModelPhotos() {
  const navigate = useNavigate()
  const location = useLocation()
  const suffix = location.pathname.slice('/model-photos'.length).replace(/^\/|\/$/g, '')
  const detail = Boolean(suffix)
  const id = detail ? modelPhotoId(suffix) : null
  const [confirmed, setConfirmed] = useState(false)
  useEffect(() => bindBackButton(() => navigate(confirmed && detail ? '/model-photos' : '/services')),
    [navigate, confirmed, detail])

  if (!confirmed) return <main className="movies-page">
    <AccountHeader><div className="movie-section-heading"><h1>模特写真</h1></div></AccountHeader>
    <div className="movie-state">
      <h2>仅限年满 18 岁的成年人</h2>
      <p>此专区包含成人内容。请确认你已年满 18 岁，并遵守所在地法律及 Telegram 规则。此自我确认不是身份或年龄验证。</p>
      <button type="button" onClick={() => setConfirmed(true)}>我已年满 18 岁，进入</button>
      <div><button type="button" onClick={() => navigate('/services')}>返回服务中心</button></div>
    </div>
  </main>
  return detail ? <ModelPhotoDetail key={suffix} id={id} /> : <ModelPhotoList />
}

function ModelPhotoList() {
  const [kind, setKind] = useModuleState('modelPhotos.kind', 'all')
  const catalog = usePagedCatalog('modelPhotos', { action: 'get_model_photos', kind }, 'items', itemKey)
  const data = catalog.data || { items: [], total: 0, has_more: false }
  useModuleScroll('modelPhotos', catalog.ready)
  return <main className="movies-page model-photos-page">
    <AccountHeader><div className="movie-section-heading"><h1>模特写真</h1></div></AccountHeader>
    <Link className="movie-back model-back" to="/services">← 返回服务中心</Link>
    <nav className="movie-categories" aria-label="作品分类">
      {[['all', '全部'], ['photos', '写真'], ['videos', '视频']].map(([value, label]) =>
        <button type="button" key={value} aria-pressed={kind === value} onClick={() => setKind(value)}>{label}</button>)}
    </nav>
    <div className="movie-section-heading"><h2>作品列表</h2><span>{catalog.loading ? '读取中…' : catalog.error && !catalog.ready ? '加载失败' : `共 ${data.total} 条`}</span></div>
    {catalog.loading ? <div className="movie-grid movie-skeleton" role="status" aria-label="正在加载作品">
      {Array.from({ length: 6 }, (_, index) => <div className="movie-skeleton-card" key={index} />)}
    </div> : catalog.error && !catalog.ready ? <div className="movie-state" role="alert"><p>{catalog.error}</p>
      <button type="button" onClick={catalog.refresh}>重新加载</button></div>
      : !data.items.length ? <div className="movie-state"><h2>暂无作品</h2><p>启用后收录的新作品会在这里展示。</p></div>
        : <div className="movie-grid">{data.items.map(item => <ModelCard key={item.id} item={item} />)}</div>}
    {catalog.ready && <LoadMore hasMore={data.has_more} busy={catalog.busy} error={catalog.error} onLoad={catalog.loadMore} />}
  </main>
}

function ModelCard({ item }) {
  const [failed, setFailed] = useState(false)
  const [retry, setRetry] = useState(0)
  useEffect(() => { setFailed(false); setRetry(0) }, [item.cover])
  return <div className="model-card-shell">
    <Link className="movie-card model-card" to={`/model-photos/${item.id}`} onClick={() => rememberModuleScroll('modelPhotos')}>
      <div className="movie-poster">
        {item.cover && !failed ? <div className="movie-cover"><img src={mediaUrl(modelMediaPath(API_BASE_URL, item.cover, retry))}
          alt="" loading="lazy" decoding="async" onError={() => setFailed(true)} /></div> : <Cover label="模特写真" />}
        <span className="movie-card-badge">{counts(item)}</span>
      </div>
      <h2>{item.title}</h2><p>{counts(item)}</p>
    </Link>
    {failed && <button className="model-cover-retry" type="button" onClick={() => { setFailed(false); setRetry(value => value + 1) }}>封面加载失败，点击重试</button>}
  </div>
}

function ModelPhotoDetail({ id }) {
  const [attempt, setAttempt] = useState(0)
  const [state, setState] = useState({ data: null, error: '', loading: Boolean(id) })
  const [viewer, setViewer] = useState(null)
  useEffect(() => {
    window.scrollTo(0, 0)
    if (!id) { setState({ data: null, error: '作品不存在', loading: false }); return undefined }
    let active = true
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), 15000)
    setState({ data: null, error: '', loading: true })
    requestModelPhoto(fetch, API_BASE_URL, tenantHeaders(), id, controller.signal)
      .then(data => { if (active) setState({ data, error: '', loading: false }) })
      .catch(error => {
        if (active) setState({ data: null, error: error.name === 'AbortError' ? '加载超时，请重试' : errorText(error), loading: false })
      }).finally(() => clearTimeout(timer))
    return () => { active = false; clearTimeout(timer); controller.abort() }
  }, [id, attempt])
  const photos = state.data?.media.filter(item => item.type === 'photo') || []
  return <main className="movies-page model-photos-page">
    <AccountHeader><div className="movie-section-heading"><h1>模特写真</h1></div></AccountHeader>
    <Link className="movie-back model-back" to="/model-photos">← 返回作品列表</Link>
    {state.loading ? <p className="movie-state" role="status">正在加载作品…</p>
      : state.error ? <div className="movie-state" role="alert"><p>{state.error}</p>
        {id && <button type="button" onClick={() => setAttempt(value => value + 1)}>重新加载</button>}</div>
        : state.data && <article className="model-detail">
          <h1>{state.data.title}</h1>
          <p className="model-meta">{counts(state.data)}{state.data.published_at ? ` · ${state.data.published_at}` : ''}</p>
          {state.data.body && <p className="model-body">{state.data.body}</p>}
          <h2>作品内容</h2>
          {!state.data.media.length ? <p className="movie-state">暂无照片或视频。</p>
            : <div className="model-media-grid">{state.data.media.map((item, index) =>
              item.type === 'photo' ? <PhotoTile key={index} item={item} index={index}
                onOpen={() => setViewer(photos.indexOf(item))} />
                : item.type === 'video' ? <button className="model-video" type="button" key={index}
                  onClick={() => openTelegramLink(item.url)}>
                  {item.thumb ? <img src={mediaSrc(item.thumb)} alt="" loading="lazy" /> : <span className="model-video-placeholder">视频</span>}
                  <span className="model-video-label">▷ 在 Telegram 查看{durationText(item.duration) ? ` · ${durationText(item.duration)}` : ''}</span>
                </button> : null)}</div>}
          <Link className="movie-back model-back" to="/model-photos">← 返回作品列表</Link>
        </article>}
    {viewer !== null && <PhotoViewer photos={photos} initialIndex={viewer} onClose={() => setViewer(null)} resolveImage={photoSrc} />}
  </main>
}

function PhotoTile({ item, index, onOpen }) {
  const [failed, setFailed] = useState(false)
  const [retry, setRetry] = useState(0)
  if (failed) return <button type="button" className="model-photo-retry" onClick={() => { setFailed(false); setRetry(value => value + 1) }}>图片加载失败，点击重试</button>
  return <button type="button" className="model-photo" aria-label={`查看第 ${index + 1} 项照片大图`} onClick={onOpen}>
    <img src={mediaUrl(modelMediaPath(API_BASE_URL, item.thumb || item.url, retry))} alt="" loading="lazy" onError={() => setFailed(true)} />
    <span>点击放大</span>
  </button>
}
