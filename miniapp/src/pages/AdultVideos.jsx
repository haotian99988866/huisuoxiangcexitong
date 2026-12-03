import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import AccountHeader from '../components/AccountHeader'
import ModuleIcon from '../components/ModuleIcon'
import { LoadMore } from '../components/ContinuousList'
import { Cover, durationText, openMovie } from './MovieList'
import { bindBackButton } from '../utils/twa'
import { rememberModuleScroll, useModuleScroll, useModuleState } from '../utils/moduleState'
import usePagedCatalog from '../utils/usePagedCatalog'
import { isLegacyModelCategory, isLegacyModelItem } from '../utils/modelPhotos'
import './MovieList.css'
import './AdultVideos.css'
import '../components/CatalogSearch.css'

const itemKey = item => item.id

export default function AdultVideos() {
  const navigate = useNavigate()
  const [confirmed, setConfirmed] = useState(false)
  useEffect(() => bindBackButton(() => navigate('/services')), [navigate])
  if (!confirmed) return <main className="movies-page adult-entry-page">
    <AccountHeader><div className="adult-entry-header">
      <button type="button" aria-label="返回服务中心" onClick={() => navigate('/services')}>←</button>
      <h1>成人观影</h1>
    </div></AccountHeader>
    <section className="adult-entry" aria-labelledby="adult-entry-title">
      <div className="adult-entry-mark" aria-hidden="true"><ModuleIcon name="adultVideos" /></div>
      <span className="adult-entry-label">成人专区 · 18+</span>
      <h2 id="adult-entry-title">仅限年满 18 岁的成年人</h2>
      <p>此专区包含成人内容。请确认你已年满 18 岁，并遵守所在地法律及 Telegram 规则。</p>
      <p className="adult-entry-note">此自我确认不是身份或年龄验证。</p>
      <button type="button" className="adult-entry-primary" onClick={() => setConfirmed(true)}>我已年满 18 岁，进入</button>
      <button type="button" className="adult-entry-back" onClick={() => navigate('/services')}>返回服务中心</button>
    </section>
  </main>
  return <AdultVideoCatalog />
}

function AdultVideoCatalog() {
  const [input, setInput] = useModuleState('adultVideos.input', '')
  const [filter, setFilter] = useModuleState('adultVideos.filter', { query: '' })
  const [savedCategory, setCategory] = useModuleState('adultVideos.category', '')
  const category = isLegacyModelCategory({ id: savedCategory }) ? '' : savedCategory
  const [categories, setCategories] = useState([])
  const catalog = usePagedCatalog('adultVideos',
    { action: 'get_adult_videos', query: filter.query, category }, 'items', itemKey)
  const { loading, error, refresh, revalidate } = catalog
  const data = catalog.data || { items: [], total: 0, has_more: false }
  const search = useRef(null)
  useModuleScroll('adultVideos', catalog.ready)
  useEffect(() => {
    const update = () => {
      if (document.visibilityState === 'visible') revalidate()
    }
    update()
    const timer = setInterval(update, 60000)
    window.addEventListener('focus', update)
    document.addEventListener('visibilitychange', update)
    return () => {
      clearInterval(timer)
      window.removeEventListener('focus', update)
      document.removeEventListener('visibilitychange', update)
    }
  }, [revalidate])
  useEffect(() => {
    if (catalog.data?.categories) setCategories(catalog.data.categories.filter(item => !isLegacyModelCategory(item)))
  }, [catalog.data])
  useEffect(() => {
    const timer = setTimeout(() => setFilter(previous => previous.query === input.trim()
      ? previous : { query: input.trim() }), 350)
    return () => clearTimeout(timer)
  }, [input, setFilter])
  return <main className="movies-page">
    <AccountHeader>
      <form className="movie-search catalog-search" role="search" onSubmit={event => {
        event.preventDefault()
        setFilter({ query: input.trim() })
        search.current?.blur()
      }}>
        <ModuleIcon name="search" />
        <input ref={search} type="search" aria-label="搜索影片" placeholder="搜索影片"
          value={input} maxLength={50} enterKeyHint="search" onChange={event => setInput(event.target.value)} />
        {input && <button type="button" aria-label="清空搜索" onClick={() => setInput('')}>×</button>}
        <button type="submit">搜索</button>
      </form>
      <nav className="movie-categories" aria-label="成人观影分类">
        <button type="button" aria-pressed={!category} onClick={() => setCategory('')}>全部</button>
        {categories.map(item => <button type="button" key={item.id}
          aria-pressed={category === item.id} onClick={() => setCategory(item.id)}>{item.name}</button>)}
      </nav>
    </AccountHeader>
    <div className="movie-section-heading"><h1>{filter.query ? '搜索结果' : categories.find(item => item.id === category)?.name || '成人观影'}</h1>
      <span>{loading ? '读取中…' : error ? '加载失败' : `共 ${data.total} 条`}</span>
      <button type="button" disabled={catalog.busy} onClick={revalidate}>更新</button></div>
    {loading ? <div className="movie-grid movie-skeleton" role="status" aria-label="正在加载影片">
      {Array.from({ length: 6 }, (_, index) => <div className="movie-skeleton-card" key={index} />)}
    </div> : error && !catalog.ready ? <div className="movie-state" role="alert"><p>{error}</p>
      <button type="button" onClick={refresh}>重新加载</button></div>
      : !data.items.filter(item => !isLegacyModelItem(item)).length ? <div className="movie-state"><h2>{filter.query ? '没有找到相关影片' : '暂无影片'}</h2>
        <p>{filter.query ? '试试其他关键词。' : '收录后会在这里展示。'}</p></div>
        : <div className="movie-grid">{data.items.filter(item => !isLegacyModelItem(item)).map(item => <button type="button" className="movie-card"
          key={item.id} onClick={() => { rememberModuleScroll('adultVideos'); openMovie(item.url) }}>
          <div className="movie-poster"><Cover src={item.cover} label="影片" />
            <span className="movie-card-badge">Telegram 播放</span><span className="movie-card-play" aria-hidden="true">▷</span>
          </div><h2>{item.title}</h2><p>{item.category} · {durationText(item.duration) || '视频'} · Telegram 播放</p>
        </button>)}</div>}
    {catalog.ready && <LoadMore hasMore={data.has_more} busy={catalog.busy}
      error={error} onLoad={catalog.loadMore} />}
  </main>
}
