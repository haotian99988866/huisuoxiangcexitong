import { useEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigate } from 'react-router-dom'
import AccountHeader from '../components/AccountHeader'
import ModuleIcon from '../components/ModuleIcon'
import { LoadMore } from '../components/ContinuousList'
import { PhotoViewer } from './Announcements'
import { durationText } from './MovieList'
import { API_BASE_URL, bindBackButton, errorText, openTelegramLink } from '../utils/twa'
import { mediaUrl, tenantHeaders } from '../utils/tenant'
import { rememberModuleScroll, useModuleScroll, useModuleState } from '../utils/moduleState'
import usePagedCatalog from '../utils/usePagedCatalog'
import { modelMediaPath, modelPhotoId, requestModelPhoto } from '../utils/modelPhotos'
import './MovieList.css'
import './ModelPhotos.css'
import '../components/CatalogSearch.css'

const itemKey = item => item.id
const filters = [['all', '全部作品'], ['photos', '写真图集'], ['videos', '影像视频']]
const photoSrc = (item, retry = 0) => mediaUrl(modelMediaPath(API_BASE_URL, item.url, retry))
const mediaSrc = path => mediaUrl(modelMediaPath(API_BASE_URL, path))
const counts = item => `${item.photo_count} 张照片 · ${item.video_count} 个视频`

function PortfolioIcon({ play = false }) {
  return <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.3" aria-hidden="true">
    {play ? <path d="m9 6 9 6-9 6z" /> : <><rect x="4" y="3" width="16" height="18" rx="1" /><path d="m4 16 5-5 4 4 3-3 4 4" /><circle cx="15" cy="8" r="1.5" /></>}
  </svg>
}

function PortfolioHeader({ detail = false, children }) {
  return <AccountHeader><div className="model-masthead">
    <Link className="model-return" to={detail ? '/model-photos' : '/services'} aria-label={detail ? '返回作品列表' : '返回服务中心'}>←</Link>
    <h1>模特写真</h1>
    {children}
  </div></AccountHeader>
}

function PortfolioPlaceholder({ video = false }) {
  return <div className="model-placeholder"><PortfolioIcon play={video} /><span>{video ? '影像作品' : '写真作品'}</span><small>暂无封面</small></div>
}

export default function ModelPhotos() {
  const navigate = useNavigate()
  const location = useLocation()
  const suffix = location.pathname.slice('/model-photos'.length).replace(/^\/|\/$/g, '')
  const detail = Boolean(suffix)
  const id = detail ? modelPhotoId(suffix) : null
  const [confirmed, setConfirmed] = useState(false)
  useEffect(() => bindBackButton(() => navigate(confirmed && detail ? '/model-photos' : '/services')),
    [navigate, confirmed, detail])

  if (!confirmed) return <main className="model-photos-page model-entry-page">
    <PortfolioHeader />
    <section className="model-entry">
      <span className="model-eyebrow">PHOTOGRAPHY & FILM</span>
      <div className="model-entry-art" aria-hidden="true"><PortfolioIcon /><span>18+</span></div>
      <h2>光影之间，<br />发现镜头里的美。</h2>
      <p className="model-entry-intro">写真与影像作品集</p>
      <div className="model-entry-notice">
        <h2>仅限年满 18 岁的成年人</h2>
        <p>此专区包含成人内容。请确认你已年满 18 岁，并遵守所在地法律及 Telegram 规则。此自我确认不是身份或年龄验证。</p>
      </div>
      <button className="model-primary" type="button" onClick={() => setConfirmed(true)}>我已年满 18 岁，进入 <span aria-hidden="true">↗</span></button>
      <Link className="model-entry-back" to="/services">返回服务中心</Link>
    </section>
  </main>
  return detail ? <ModelPhotoDetail key={suffix} id={id} /> : <ModelPhotoList />
}

function ModelPhotoList() {
  const [kind, setKind] = useModuleState('modelPhotos.kind', 'all')
  const [queryInput, setQueryInput] = useModuleState('modelPhotos.searchInput', '')
  const [query, setQuery] = useModuleState('modelPhotos.search', '')
  const searchRef = useRef(null)
  const catalog = usePagedCatalog('modelPhotos', { action: 'get_model_photos', kind, query }, 'items', itemKey)
  const data = catalog.data || { items: [], total: 0, has_more: false }
  useModuleScroll('modelPhotos', catalog.ready)
  return <main className="model-photos-page">
    <AccountHeader>
      <form className="movie-search catalog-search" role="search" onSubmit={event => {
        event.preventDefault(); setQuery(queryInput.trim()); searchRef.current?.blur()
      }}>
        <ModuleIcon name="search" />
        <input ref={searchRef} type="search" aria-label="搜索模特、作品标题或说明" placeholder="搜索模特、作品"
          value={queryInput} maxLength={50} enterKeyHint="search" onChange={event => setQueryInput(event.target.value)} />
        {queryInput && <button type="button" aria-label="清空写真搜索"
          onClick={() => { setQueryInput(''); setQuery('') }}>×</button>}
        <button type="submit">搜索</button>
      </form>
      <nav className="movie-categories" aria-label="作品分类">
        {filters.map(([value, label]) =>
          <button type="button" key={value} aria-pressed={kind === value} onClick={() => setKind(value)}>{label}</button>)}
      </nav>
    </AccountHeader>
    <div className="movie-section-heading"><div>
      <h1>{query ? `“${query}”的搜索结果` : filters.find(([value]) => value === kind)?.[1] || '全部作品'}</h1>
      <p aria-live="polite">{catalog.loading ? '读取中…' : catalog.error && !catalog.ready ? '加载失败' : `${data.total} 组作品`}</p>
    </div>
    </div>
    {catalog.loading ? <div className="model-gallery model-skeleton" role="status" aria-label="正在加载作品">
      {Array.from({ length: 6 }, (_, index) => <div className="model-skeleton-card" key={index} />)}
    </div> : catalog.error && !catalog.ready ? <div className="model-state" role="alert"><PortfolioIcon /><h2>作品暂未加载</h2><p>{catalog.error}</p>
      <button type="button" onClick={catalog.refresh}>重新加载</button></div>
      : !data.items.length ? <div className="model-state"><PortfolioIcon /><h2>{query ? '没有找到相关作品' : kind === 'all' ? '作品正在路上' : '此分类暂无作品'}</h2>
        <p>{query ? '试试模特名字、作品关键词，或切换其他分类。' : kind === 'all' ? '新收录的写真与影像，会在这里与你相遇。' : '可以切换其他分类，看看已收录的作品。'}</p>
        {query && <button type="button" onClick={() => { setQueryInput(''); setQuery('') }}>清空搜索</button>}</div>
        : <div className="model-gallery">{data.items.map(item => <ModelCard key={item.id} item={item} />)}</div>}
    {catalog.ready && <LoadMore hasMore={data.has_more} busy={catalog.busy} error={catalog.error} onLoad={catalog.loadMore} />}
  </main>
}

function ModelCard({ item }) {
  const [failed, setFailed] = useState(false)
  const [retry, setRetry] = useState(0)
  useEffect(() => { setFailed(false); setRetry(0) }, [item.cover])
  return <div className="model-card-shell">
    <Link className="model-card" to={`/model-photos/${item.id}`} onClick={() => rememberModuleScroll('modelPhotos')}>
      <div className="model-poster">
        {item.cover && !failed ? <img src={mediaUrl(modelMediaPath(API_BASE_URL, item.cover, retry))}
          alt="" loading="lazy" decoding="async" onError={() => setFailed(true)} /> : <PortfolioPlaceholder video={!item.photo_count && item.video_count > 0} />}
        <span className="model-card-type">{item.photo_count ? '写真' : '影像'}</span>
        {item.video_count > 0 && <span className="model-card-play" aria-label="包含视频"><PortfolioIcon play /></span>}
        <span className="model-card-count">{counts(item)}</span>
      </div>
      <div className="model-card-caption"><h3>{item.title}</h3><span aria-hidden="true">↗</span></div>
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
  return <main className="model-photos-page">
    <PortfolioHeader detail />
    {state.loading ? <div className="model-state" role="status"><PortfolioIcon /><p>正在展开作品…</p></div>
      : state.error ? <div className="model-state" role="alert"><PortfolioIcon /><h2>暂时无法查看</h2><p>{state.error}</p>
        {id && <button type="button" onClick={() => setAttempt(value => value + 1)}>重新加载</button>}</div>
        : state.data && <article className="model-detail">
          <header className="model-detail-heading">
            <span className="model-eyebrow">PHOTO STORY / {state.data.id}</span>
            <h2>{state.data.title}</h2>
            <p className="model-meta">{counts(state.data)}</p>
            {state.data.published_at && <time className="model-date">{state.data.published_at}</time>}
          </header>
          <div className="model-content-heading"><h3>作品影集</h3><span>照片可放大 · 视频跳转原帖</span></div>
          {!state.data.media.length ? <p className="model-state">暂无照片或视频。</p>
            : <div className="model-media-grid">{state.data.media.map((item, index) =>
              item.type === 'photo' ? <PhotoTile key={index} item={item} index={index}
                onOpen={() => setViewer(photos.indexOf(item))} />
                : item.type === 'video' ? <button className="model-video" type="button" key={index}
                  onClick={() => openTelegramLink(item.url)}>
                  {item.thumb ? <img src={mediaSrc(item.thumb)} alt="" loading="lazy" /> : <PortfolioPlaceholder video />}
                  <span className="model-video-play"><PortfolioIcon play /></span>
                  <span className="model-video-label">在 Telegram 查看{durationText(item.duration) ? ` · ${durationText(item.duration)}` : ''}<span aria-hidden="true"> ↗</span></span>
                </button> : null)}</div>}
          {state.data.body && <details className="model-description"><summary>作品说明</summary><p className="model-body">{state.data.body}</p></details>}
          <Link className="model-bottom-back" to="/model-photos">← 返回作品列表</Link>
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
