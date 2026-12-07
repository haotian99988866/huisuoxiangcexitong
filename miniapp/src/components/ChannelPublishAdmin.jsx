import { useEffect, useRef, useState } from 'react'
import { localDateInput, requestAdmin, utcExpiry } from '../utils/admin'
import { openTelegramLink } from '../utils/twa'
import { recommendationKinds } from '../utils/venueRecommendations'
import VenueRecommendationAdmin from './VenueRecommendationAdmin'
import './ChannelPublishAdmin.css'

const stateLabels = { pending: '排队中', sending: '发送中', sent: '已发布', failed: '失败', uncertain: '结果待核对' }
const sameTargets = (a, b) => a.length === b.length && a.every((value, index) => value === b[index])
const draftBaseline = item => ({ title: item.title, body: item.body, channels: item.selected_channels || [] })

function DraftPhoto({ postId, mediaId }) {
  const [url, setUrl] = useState('')
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)
  const [expanded, setExpanded] = useState(false)
  useEffect(() => {
    let active = true
    let objectUrl
    setUrl('')
    setError('')
    requestAdmin('admin_channel_publish_photo', { id: postId, media_id: mediaId }, { blob: true })
      .then(blob => {
        if (active) { objectUrl = URL.createObjectURL(blob); setUrl(objectUrl) }
      })
      .catch(failure => { if (active) setError(failure.message) })
    return () => { active = false; if (objectUrl) URL.revokeObjectURL(objectUrl) }
  }, [postId, mediaId, attempt])
  useEffect(() => {
    if (!expanded) return
    const close = event => { if (event.key === 'Escape') setExpanded(false) }
    window.addEventListener('keydown', close)
    return () => window.removeEventListener('keydown', close)
  }, [expanded])
  if (url) return <>
    <button className="channel-photo-button" type="button" aria-label="放大草稿照片" onClick={() => setExpanded(true)}>
      <img src={url} alt="草稿照片" onError={() => { setUrl(''); setError('照片无法显示，请重试') }} />
    </button>
    {expanded && <div className="channel-photo-viewer" role="dialog" aria-modal="true" aria-label="草稿照片预览">
      <button type="button" autoFocus onClick={() => setExpanded(false)}>关闭</button>
      <img src={url} alt="草稿照片大图" />
    </div>}
  </>
  if (error) return <div className="channel-photo-pending"><small>{error}</small>
    <button type="button" onClick={() => setAttempt(value => value + 1)}>重试照片</button></div>
  return <div className="channel-photo-pending"><small>照片加载中…</small></div>
}

function MediaList({ postId, media, busy, onRemove }) {
  if (!media.length) return <p>无媒体，可发布纯文字。</p>
  return <ul>{media.map((item, index) => <li key={item.id}>
    {item.kind === 'photo' ? <DraftPhoto postId={postId} mediaId={item.id} /> :
      <div className="channel-video-placeholder">视频</div>}
    <div className="channel-media-detail">
      <span className="channel-media-label">{item.kind === 'photo' ? '照片' : '视频'} {index + 1}</span>
      {item.kind === 'video' && <small>视频请在来源核对，发布后从频道查看。</small>}
      {!item.removable && <small>机器人转发</small>}
      {onRemove && item.removable && <button type="button" disabled={busy} onClick={() => onRemove(item)}>移除</button>}
    </div>
  </li>)}</ul>
}

function RecommendationVideo({ postId, mediaId }) {
  const [url, setUrl] = useState('')
  const [error, setError] = useState('')
  useEffect(() => {
    let active = true
    let objectUrl
    setUrl('')
    setError('')
    requestAdmin('admin_channel_publish_recommendation_video', { id: postId, media_id: mediaId },
      { blob: true, timeoutMs: 120000 }).then(blob => {
      if (active) { objectUrl = URL.createObjectURL(blob); setUrl(objectUrl) }
    }).catch(failure => { if (active) setError(failure.message) })
    return () => { active = false; if (objectUrl) URL.revokeObjectURL(objectUrl) }
  }, [postId, mediaId])
  return error ? <small role="alert">{error}</small> : url ?
    <video className="channel-recommendation-video" src={url} controls playsInline preload="metadata" aria-label="推荐视频预览" /> :
    <small>视频预览加载中…</small>
}

export default function ChannelPublishAdmin() {
  const [drafts, setDrafts] = useState([])
  const [channels, setChannels] = useState([])
  const [jobs, setJobs] = useState([])
  const [selected, setSelected] = useState('')
  const [title, setTitle] = useState('')
  const [body, setBody] = useState('')
  const [targets, setTargets] = useState([])
  const [baseline, setBaseline] = useState(null)
  const [channelSearch, setChannelSearch] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [statusError, setStatusError] = useState('')
  const [notice, setNotice] = useState('')
  const [preview, setPreview] = useState(null)
  const [retry, setRetry] = useState(null)
  const [toChannels, setToChannels] = useState(false)
  const [toRecommendation, setToRecommendation] = useState(false)
  const [recommendationMedia, setRecommendationMedia] = useState('')
  const [recommendationKind, setRecommendationKind] = useState('activity')
  const [startsAt, setStartsAt] = useState(() => localDateInput(new Date().toISOString()))
  const [endsAt, setEndsAt] = useState(() => localDateInput(new Date(Date.now() + 7 * 86400000).toISOString()))
  const [mediaState, setMediaState] = useState(null)
  const [mediaRefresh, setMediaRefresh] = useState(0)
  const [uncertain, setUncertain] = useState(false)
  const inFlight = useRef(false)
  const current = drafts.find(item => item.id === selected)
  const visibleChannels = channels.filter(channel => channel.name.toLocaleLowerCase().includes(channelSearch.trim().toLocaleLowerCase()))
  const dirty = Boolean(baseline && (title !== baseline.title || body !== baseline.body || !sameTargets(targets, baseline.channels)))
  const workflowDirty = dirty || toChannels || toRecommendation
  const canLeaveDraft = () => !workflowDirty || window.confirm('未保存的文字、频道选择或当前发布设置将丢失。确定继续吗？')
  const channelName = key => channels.find(channel => channel.key === key)?.name || `不可用频道（${key}）`

  const refresh = async () => {
    const [data, status] = await Promise.all([
      requestAdmin('admin_channel_publish_drafts'),
      requestAdmin('admin_channel_publish_jobs'),
    ])
    setDrafts(data.items)
    setChannels(data.channels)
    setJobs(status.items)
    setStatusError('')
    return data
  }
  useEffect(() => { refresh().catch(failure => setError(failure.message)) }, [])
  useEffect(() => {
    const timer = setInterval(() => {
      if (document.visibilityState !== 'visible') return
      requestAdmin('admin_channel_publish_jobs').then(result => { setJobs(result.items); setStatusError('') })
        .catch(failure => setStatusError(`状态刷新失败：${failure.message}`))
    }, 30000)
    return () => clearInterval(timer)
  }, [])
  useEffect(() => {
    if (!workflowDirty) return
    const warn = event => { event.preventDefault(); event.returnValue = '' }
    window.addEventListener('beforeunload', warn)
    return () => window.removeEventListener('beforeunload', warn)
  }, [workflowDirty])
  useEffect(() => {
    if (!selected || !toRecommendation || !recommendationMedia) { setMediaState(null); return }
    let active = true
    let timer
    const check = () => {
      requestAdmin('admin_channel_publish_recommendation_media', { id: selected, media_id: recommendationMedia })
        .then(result => {
          if (!active) return
          setMediaState(result)
          if (result.state === 'queued') timer = setTimeout(check, 15000)
        }).catch(failure => { if (active) setMediaState({ state: 'error', error: failure.message }) })
    }
    setMediaState({ state: 'loading' })
    check()
    return () => { active = false; clearTimeout(timer) }
  }, [selected, toRecommendation, recommendationMedia, mediaRefresh])

  const run = async operation => {
    if (inFlight.current) return
    inFlight.current = true
    setBusy(true)
    setError('')
    setNotice('')
    try { await operation() } catch (failure) { setError(failure.message) }
    finally { inFlight.current = false; setBusy(false) }
  }
  const loadDraft = item => {
    setSelected(item?.id || '')
    setTitle(item?.title || '')
    setBody(item?.body || '')
    setTargets(item?.selected_channels || [])
    setBaseline(item ? draftBaseline(item) : null)
    setChannelSearch('')
    setPreview(null)
    setToChannels(false)
    setToRecommendation(false)
    setRecommendationMedia('')
    setRecommendationKind('activity')
    setStartsAt(localDateInput(new Date().toISOString()))
    setEndsAt(localDateInput(new Date(Date.now() + 7 * 86400000).toISOString()))
    setUncertain(false)
  }
  const choose = id => {
    if (id === selected || !canLeaveDraft()) return
    loadDraft(drafts.find(draft => draft.id === id))
    setError('')
    setNotice('')
  }
  const refreshAll = () => {
    if (!canLeaveDraft()) return
    run(async () => {
      const data = await refresh()
      if (selected) {
        const item = data.items.find(draft => draft.id === selected)
        loadDraft(item)
        if (!item) setNotice('该草稿已不存在或已发布，请查看发布状态。')
      }
    })
  }
  const create = () => {
    if (!canLeaveDraft()) return
    run(async () => {
      const item = await requestAdmin('admin_channel_publish_create')
      const data = await refresh()
      loadDraft(data.items.find(draft => draft.id === item.id))
    })
  }
  const upload = event => {
    const files = Array.from(event.target.files || [])
    event.target.value = ''
    if (!files.length) return
    run(async () => {
      if (!current) throw new Error('请先选择草稿')
      if (current.media.length + files.length > 10) throw new Error('每条内容最多添加10个媒体')
      try {
        for (const file of files) {
          await requestAdmin('admin_channel_publish_upload', { id: selected }, {
            uploadPath: '/admin-channel-publish-upload', file, fileField: 'media', timeoutMs: 180000,
            timeoutMessage: '上传结果未确认，请先刷新草稿核对，勿重复上传。',
          })
        }
      } finally { await refresh() }
      setNotice('媒体已添加')
    })
  }
  const saveChanges = async () => {
    const saved = { title: title.trim(), body: body.trim(), channels: [...targets] }
    try {
      await requestAdmin('admin_channel_publish_save', {
        id: selected, title, body, channels: targets,
        expected_draft: { title: baseline.title, body: baseline.body }, expected_channels: baseline.channels,
      }, { timeoutMessage: '保存结果未确认，请先刷新草稿核对。' })
    } catch (failure) {
      if (failure.status) throw failure
      throw new Error('保存结果未确认，请先刷新草稿核对。')
    }
    setBaseline(saved)
    setTitle(saved.title)
    setBody(saved.body)
    try { await refresh() } catch (failure) { throw new Error(`草稿已保存，但刷新失败：${failure.message}`) }
    return saved
  }
  const save = () => run(async () => { await saveChanges(); setNotice('草稿和频道选择已保存') })
  const remove = media => run(async () => {
    const result = await requestAdmin('admin_channel_publish_remove', { id: selected, media_id: media.id })
    await refresh()
    setNotice(result.warning || '媒体已移除')
  })
  const openPreview = () => run(async () => {
    if (!toChannels && !toRecommendation) throw new Error('请选择至少一个发布位置')
    if (toChannels && !targets.length) throw new Error('请选择发布频道')
    if (toRecommendation && (!recommendationMedia || mediaState?.state !== 'ready')) throw new Error('请选择并等待推荐媒体准备完成')
    if (toRecommendation && (title.trim().length > 80 || !body.trim() || body.trim().length > 1000)) {
      throw new Error('共享推荐标题最多80字，正文须填写适用条件且不超过1000字')
    }
    const recommendation = toRecommendation ? {
      media_id: recommendationMedia, kind: recommendationKind,
      starts_at: utcExpiry(startsAt), ends_at: utcExpiry(endsAt),
    } : null
    if (recommendation && (!recommendation.starts_at || !recommendation.ends_at ||
        Date.parse(recommendation.starts_at) >= Date.parse(recommendation.ends_at))) {
      throw new Error('推荐结束时间须晚于开始时间')
    }
    const saved = await saveChanges()
    const expectedDraft = { title: saved.title, body: saved.body }
    const result = await requestAdmin('admin_channel_publish_unified_preview', {
      id: selected, title: saved.title, body: saved.body, channels: toChannels ? saved.channels : [],
      expected_selection: saved.channels, expected_draft: expectedDraft,
      to_channels: toChannels, to_recommendation: toRecommendation, recommendation,
    }, { timeoutMs: 120000, timeoutMessage: '预览处理超时，请检查推荐媒体后重试。' })
    setPreview(result)
  })
  const publish = () => run(async () => {
    try {
      await requestAdmin('admin_channel_publish_unified_confirm', {
        ...preview, expected_media_ids: preview.media_ids, confirmed: true,
      }, { timeoutMs: 120000, timeoutMessage: '发布结果未确认，请核对状态后用原内容重试。' })
    } catch (failure) {
      if (failure.status && failure.status < 500 && !uncertain) throw failure
      setUncertain(true)
      throw new Error('发布结果未确认，请核对推荐及频道状态后用原内容重试，勿重新创建。')
    }
    const resultNotice = [
      preview.to_recommendation ? '共享推荐已保存，将在有效期内展示' : '',
      preview.to_channels ? '内容已进入小程序，频道发布已排队' : '',
    ].filter(Boolean).join('；')
    loadDraft(null)
    setNotice(resultNotice)
    try { await refresh() } catch (failure) { throw new Error(`内容已发布，但状态刷新失败：${failure.message}`) }
  })
  const retryJob = () => run(async () => {
    await requestAdmin('admin_channel_publish_retry', { id: retry.id, channel: retry.channel_key, confirmed: true })
    setRetry(null)
    await refresh()
    setNotice('任务已重新排队')
  })
  const groups = jobs.reduce((result, job) => {
    const group = result.find(item => item.id === job.id)
    if (group) group.jobs.push(job)
    else result.push({ id: job.id, title: job.title, jobs: [job] })
    return result
  }, [])

  return <section className="channel-admin">
    <header className="channel-admin-header"><h2>频道内容发布</h2>
      <p>选择发布到频道、共享推荐或两者。</p></header>
    {!preview && <div className="channel-toolbar">
      <button className="channel-primary" type="button" disabled={busy} onClick={create}>＋ 新建草稿</button>
      <button type="button" aria-label="刷新草稿和状态" disabled={busy} onClick={refreshAll}>刷新</button>
      <button type="button" aria-label="打开发布机器人" onClick={() => openTelegramLink('https://t.me/haotianpdzf_bot')}>发布机器人</button>
    </div>}
    {error && !preview && !current && <p role="alert" className="admin-error">{error}</p>}
    {notice && <p role="status" className="admin-notice">{notice}</p>}
    {!preview && <section className="channel-admin-card">
      <h3><span className="channel-step">1</span> 选择草稿</h3>
      <label>草稿列表
        <select value={selected} disabled={busy} onChange={event => choose(event.target.value)}>
          <option value="">选择草稿</option>
          {drafts.map(item => <option value={item.id} key={item.id}>{item.title || '未命名草稿'} · {item.media.length} 个媒体</option>)}
        </select>
      </label>
      {!drafts.length && <small>还没有草稿。可在此新建，或向发布机器人转发内容后刷新。</small>}
    </section>}
    {current && !preview && <div className="channel-editor">
      <h3><span className="channel-step">2</span> 编辑内容</h3>
      {current.invalid_reason && <p role="alert" className="admin-error">{current.invalid_reason}</p>}
      {current.last_received && <p className="channel-info">转发媒体组接收后至少等待30秒，请在机器人里核对相册完整；迟到的媒体仍可能出现。</p>}
      <label>标题 <small>{title.length}/120</small><input value={title} disabled={busy} maxLength={120} onChange={event => setTitle(event.target.value)} /></label>
      <label>正文 <small>{body.length}/4000</small><textarea value={body} disabled={busy} maxLength={4000} rows={6} onChange={event => setBody(event.target.value)} /></label>
      <div className="channel-media"><strong>媒体 <span>{current.media.length}/10</span></strong>
        <MediaList postId={selected} media={current.media} busy={busy} onRemove={remove} />
        <label className="channel-upload">＋ 添加照片或视频
          <input type="file" multiple accept="image/jpeg,image/png,image/webp,video/mp4,video/webm" disabled={busy} onChange={upload} />
        </label>
        <small>最多10个；照片不超过10 MB，视频不超过50 MB。</small>
      </div>
      <fieldset className="channel-destinations"><legend><span className="channel-step">3</span> 选择发布位置</legend>
        <label><input type="checkbox" checked={toChannels} disabled={busy} onChange={event => setToChannels(event.target.checked)} />
          <span>内容专区和频道 <small>确认后进入内容专区，并排队发送到所选频道</small></span></label>
        <label><input type="checkbox" checked={toRecommendation} disabled={busy} onChange={event => setToRecommendation(event.target.checked)} />
          <span>会所／外送共享推荐 <small>在有效期内显示于共享轮播</small></span></label>
      </fieldset>
      {toRecommendation && <fieldset className="channel-recommendation"><legend>共享推荐设置</legend>
        <p className="channel-info">请选择一个媒体，标题最多80字、正文须填写适用条件且不超过1000字。核实真实信息、人员成年／本人授权及媒体使用许可。</p>
        <label>推荐媒体
          <select value={recommendationMedia} disabled={busy} onChange={event => setRecommendationMedia(event.target.value)}>
            <option value="">选择一个照片或视频</option>
            {current.media.map((item, index) => <option key={item.id} value={item.id}>{item.kind === 'photo' ? '照片' : '视频'} {index + 1}</option>)}
          </select>
        </label>
        {recommendationMedia && <div className="channel-media-preparation" role="status">
          {mediaState?.state === 'ready' ? '推荐媒体已就绪' : mediaState?.state === 'failed' ?
            `推荐媒体准备失败：${mediaState.error || '请检查发布机器人日志'}。后台将在约一小时后重试；刷新仅检查状态。` :
            mediaState?.state === 'error' ? `无法检查推荐媒体：${mediaState.error}` : '推荐媒体准备中，转发媒体按限流依次下载。'}
          {mediaState?.state !== 'ready' && <button type="button" disabled={busy} onClick={() => setMediaRefresh(value => value + 1)}>刷新媒体状态</button>}
        </div>}
        {mediaState?.state === 'ready' && mediaState.kind === 'video' &&
          <RecommendationVideo postId={selected} mediaId={recommendationMedia} />}
        <label>推荐类型<select value={recommendationKind} disabled={busy} onChange={event => setRecommendationKind(event.target.value)}>
          {Object.entries(recommendationKinds).map(([key, value]) => <option key={key} value={key}>{value}</option>)}
        </select></label>
        <label>开始时间<input type="datetime-local" value={startsAt} disabled={busy} onChange={event => setStartsAt(event.target.value)} /></label>
        <label>结束时间<input type="datetime-local" value={endsAt} disabled={busy} onChange={event => setEndsAt(event.target.value)} /></label>
        <small>按本设备时区填写，过期后自动停止展示。照片不超过5MB，视频不超过20MB。</small>
      </fieldset>}
      {toChannels && <fieldset><legend>选择发布频道</legend>
        {!channels.length && <small>暂无已确认有发帖权限的频道，请在发布机器人发送 /channels 选择已有频道。</small>}
        <div className="channel-target-summary"><span>可选 {channels.length} 个 · 已选 <strong>{targets.length}</strong> 个</span>
          {targets.length > 0 && <button type="button" disabled={busy} onClick={() => setTargets([])}>清空选择</button>}
        </div>
        {targets.length > 0 && <div className="channel-selected"><strong>已选：</strong>{targets.map(key =>
          <button type="button" key={key} disabled={busy} onClick={() => setTargets(targets.filter(item => item !== key))}
            aria-label={`移除${channelName(key)}`}>{channelName(key)} ×</button>)}</div>}
        {channels.length > 0 && <>
          <label className="channel-target-search">搜索频道
            <input type="search" value={channelSearch} disabled={busy} placeholder="输入频道名称" onChange={event => setChannelSearch(event.target.value)} />
          </label>
          {visibleChannels.length ? <div className="channel-target-grid">{visibleChannels.map(channel => <label
            className={targets.includes(channel.key) ? 'is-selected' : ''} key={channel.key}>
            <input type="checkbox" disabled={busy} checked={targets.includes(channel.key)} onChange={event => setTargets(
              event.target.checked ? [...targets, channel.key] : targets.filter(item => item !== channel.key)
            )} /><span>{channel.name}</span>
          </label>)}</div> : <small role="status">没有找到匹配的频道。</small>}
        </>}
      </fieldset>}
      <div className="channel-admin-actions channel-editor-actions">
        {error && <p role="alert" className="admin-error">{error}</p>}
        <button type="button" disabled={busy || !title.trim()} onClick={save}>保存草稿</button>
        <button className="channel-primary" type="button" disabled={busy || !title.trim() || (!toChannels && !toRecommendation) ||
          (toChannels && !targets.length) || (toRecommendation && mediaState?.state !== 'ready') || Boolean(current.invalid_reason)}
          onClick={openPreview}>预览发布{toChannels && targets.length ? `（${targets.length}）` : ''}</button>
        <small>{dirty ? '有未保存的文字或频道选择' : toChannels || toRecommendation ? '发布位置和推荐设置仅在当前页面保留' : '填写标题并选择发布位置'}</small>
      </div>
    </div>}
    {preview && <section className="channel-preview" aria-label="发布预览">
      <h3><span className="channel-step">4</span> 核对发布预览</h3>
      {preview.to_channels && <p className="channel-info">发布到 {preview.channels.length} 个频道：{preview.channels.map(channelName).join('、')} · {preview.media_ids.length} 个媒体</p>}
      {preview.to_recommendation && <p className="channel-info">共享推荐：{recommendationKinds[preview.recommendation.kind]} · 媒体 {current?.media.findIndex(item => item.id === preview.recommendation.media_id) + 1} · {new Date(preview.recommendation.starts_at).toLocaleString('zh-CN')} 至 {new Date(preview.recommendation.ends_at).toLocaleString('zh-CN')}</p>}
      {preview.to_recommendation && <div className="channel-preview-block"><strong>选中的推荐媒体</strong>
        {current?.media.find(item => item.id === preview.recommendation.media_id)?.kind === 'photo' ?
          <DraftPhoto postId={selected} mediaId={preview.recommendation.media_id} /> :
          <RecommendationVideo postId={selected} mediaId={preview.recommendation.media_id} />}
      </div>}
      <div className="channel-preview-block"><strong>{preview.to_channels ? '小程序内容' : '共享推荐内容'}</strong><h4>{preview.title}</h4><p>{preview.body || '无正文'}</p>
        {preview.to_channels && <div className="channel-media"><MediaList postId={selected} media={current?.media.filter(item => preview.media_ids.includes(item.id)) || []} /></div>}
      </div>
      {preview.to_channels && <div className="channel-preview-block"><strong>频道文字{preview.media_ids.length ? '（首条媒体说明）' : ''}</strong>
        <p>{preview.caption}</p><small>频道文字过长时会截断，完整正文仍在小程序显示。转发时请保留说明，避免丢失链接。</small>
      </div>}
      {current?.last_received && <p className="channel-info">请在机器人里核对相册完整；迟到的媒体仍可能出现。</p>}
      {preview.to_channels && <p>确认后内容立即进入小程序，频道按队列发布。照片可能需要准备；视频通过已发布的频道查看。</p>}
      {preview.to_recommendation && <p>确认表示已核实推荐真实、适用条件、人员成年／本人授权及媒体使用许可；仅在有效期内展示。</p>}
      {error && <p role="alert" className="admin-error">{error}</p>}
      <div className="channel-admin-actions">
        <button className="channel-primary" type="button" disabled={busy} onClick={publish}>{uncertain ? '核对后按原内容重试' : '确认发布'}</button>
        <button type="button" disabled={busy || uncertain} onClick={() => { setPreview(null); setError('') }}>继续编辑</button>
      </div>
    </section>}
    {!preview && <details className="channel-recommendation-management">
      <summary>管理已有共享推荐</summary>
      <VenueRecommendationAdmin allowCreate={false} />
    </details>}
    {!preview && <section className="channel-status"><h3>最近发布状态</h3>
      <p>显示最近 20 条内容的各频道进度，页面打开时每 30 秒刷新。</p>
      {statusError && <p role="alert" className="admin-error">{statusError}</p>}
      {groups.length ? <div className="channel-job-groups">{groups.map(group => <details key={group.id} open>
        <summary><strong>{group.title}</strong><span>{Object.entries(stateLabels).map(([state, label]) => {
          const count = group.jobs.filter(job => job.state === state).length
          return count ? `${label} ${count}` : null
        }).filter(Boolean).join(' · ')}</span></summary>
        <ul className="channel-jobs">{group.jobs.map(job => <li key={`${job.id}-${job.channel_key}`}>
          <div><strong>{job.channel}</strong><span className={`channel-job-state channel-job-${job.state}`}>{stateLabels[job.state] || job.state}</span></div>
          {job.error && <small>{job.error}</small>}
          {job.state === 'uncertain' && <p className="channel-warning">发送结果不明确，请先检查频道，切勿盲目重试。</p>}
          {['failed', 'uncertain'].includes(job.state) && <button type="button" disabled={busy} onClick={() => setRetry(job)}>核对后重试</button>}
        </li>)}</ul>
      </details>)}</div> : <p>暂无发布任务</p>}
    </section>}
    {retry && <section className="channel-preview" role="alert">
      <h3>确认重新发布</h3><p>请先到「{retry.channel}」核对“{retry.title}”没有发布。重复发送可能产生重复帖子。</p>
      <div className="channel-admin-actions">
        <button type="button" disabled={busy} onClick={retryJob}>已核对，重新排队</button>
        <button type="button" disabled={busy} onClick={() => setRetry(null)}>取消</button>
      </div>
    </section>}
  </section>
}
