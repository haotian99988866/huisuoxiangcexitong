import { useEffect, useMemo, useRef, useState } from 'react'
import { requestAdmin } from '../utils/admin'

function requestId() {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), value =>
    value.toString(16).padStart(2, '0')).join('')
}

export default function LinkAdmin() {
  const [groups, setGroups] = useState([])
  const [links, setLinks] = useState([])
  const [query, setQuery] = useState('')
  const [groupFilter, setGroupFilter] = useState('all')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [editor, setEditor] = useState(null)
  const [confirmation, setConfirmation] = useState(null)
  const mounted = useRef(true)
  const confirmRef = useRef(null)

  const load = async () => {
    setBusy(true)
    setError('')
    try {
      const result = await requestAdmin('admin_links')
      if (!mounted.current) return
      setGroups(result.groups || [])
      setLinks(result.links || [])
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

  useEffect(() => {
    if (confirmation) confirmRef.current?.scrollIntoView({ block: 'nearest' })
  }, [confirmation])

  const visible = useMemo(() => {
    const needle = query.trim().toLowerCase()
    return links.filter(item => {
      if (groupFilter !== 'all' && item.group_key !== groupFilter) return false
      if (!needle) return true
      return [item.label, item.url, item.used_by, item.link_key].some(value =>
        String(value || '').toLowerCase().includes(needle))
    })
  }, [links, query, groupFilter])

  const startEdit = item => {
    setNotice('')
    setConfirmation(null)
    setEditor({ link: item, label: item.label, url: item.url })
  }

  const save = async () => {
    if (!confirmation || busy) return
    setBusy(true)
    setError('')
    setNotice('')
    try {
      await requestAdmin('admin_link_save', {
        link_key: confirmation.link.link_key,
        label: confirmation.label,
        url: confirmation.url,
        revision: confirmation.link.revision,
        request_id: requestId(),
        confirmed: true,
      })
      if (!mounted.current) return
      setNotice(`已保存「${confirmation.label}」。之后新生成的按钮和链接会使用新值，已发出的历史内容保持原样。`)
      setConfirmation(null)
      setEditor(null)
      await load()
    } catch (failure) {
      if (!mounted.current) return
      setConfirmation(null)
      setError(`${failure.message}。请刷新核对当前链接后再操作。`)
    } finally {
      if (mounted.current) setBusy(false)
    }
  }

  return <section className="link-admin">
    <div className="admin-header">
      <h2>链接维护</h2>
      <button type="button" disabled={busy} onClick={load}>{busy ? '处理中…' : '刷新'}</button>
    </div>
    <p className="admin-hint">
      不同入口可以使用相同链接，各自维护按钮名称。保存后只影响新菜单、新帖按钮和新入口，已发出的历史按钮和链接不会改写。
    </p>
    <div className="link-admin-toolbar">
      <label className="link-admin-search">
        <span className="music-sr-only">搜索链接</span>
        <input value={query} onChange={event => setQuery(event.target.value)} placeholder="搜索名称、链接或用途" />
      </label>
      <label className="link-admin-filter">
        <span className="music-sr-only">按分组筛选</span>
        <select aria-label="按分组筛选" value={groupFilter} onChange={event => setGroupFilter(event.target.value)}>
          <option value="all">全部分组</option>
          {groups.map(group => <option key={group.key} value={group.key}>{group.label}</option>)}
        </select>
      </label>
    </div>
    {error && <p className="admin-error" role="alert">{error}</p>}
    {notice && <p className="admin-notice" role="status">{notice}</p>}
    {confirmation && <div ref={confirmRef} className="admin-confirm" role="group" aria-label="确认链接变更">
      <strong>确认保存「{confirmation.label}」</strong>
      <p>原名称：{confirmation.link.label}</p>
      <p>新名称：{confirmation.label}</p>
      <p>原链接：{confirmation.link.url}</p>
      <p>新链接：{confirmation.url}</p>
      <p>影响范围：{confirmation.link.used_by}。历史已发布按钮和链接保持不变。</p>
      <div className="admin-actions">
        <button type="button" disabled={busy} onClick={() => setConfirmation(null)}>返回修改</button>
        <button type="button" disabled={busy} onClick={save}>{busy ? '保存中…' : '确认并保存'}</button>
      </div>
    </div>}
    {!visible.length && !busy && !error && <p className="admin-hint">没有匹配的链接。</p>}
    {groups.map(group => {
      const items = visible.filter(item => item.group_key === group.key)
      if (!items.length) return null
      return <section className="link-admin-group" key={group.key}>
        <h3>{group.label}</h3>
        <div className="link-admin-table-wrap">
          <table className="link-admin-table">
            <thead>
              <tr>
                <th>按钮名称</th>
                <th>链接</th>
                <th>用途</th>
                <th>最近更新</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {items.map(item => {
                const editing = editor?.link.link_key === item.link_key && !confirmation
                return <tr key={item.link_key} className={`${item.parent_key ? 'is-child' : ''}${editing ? ' is-editing' : ''}`}>
                  <td>
                    {editing
                      ? <input aria-label={`${item.label}按钮名称`} maxLength={32} value={editor.label}
                          onChange={event => setEditor({ ...editor, label: event.target.value })} />
                      : <strong>{item.label}</strong>}
                  </td>
                  <td>
                    {editing
                      ? <input aria-label={`${item.label}链接`} value={editor.url}
                          onChange={event => setEditor({ ...editor, url: event.target.value })} />
                      : <a href={item.url} target="_blank" rel="noreferrer">{item.url}</a>}
                  </td>
                  <td>{item.used_by}</td>
                  <td>{item.updated_at || '尚未调整'}</td>
                  <td>
                    {editing
                      ? <div className="link-admin-row-actions">
                          <button type="button" disabled={busy} onClick={() => setEditor(null)}>取消</button>
                          <button type="button" disabled={busy} onClick={() => setConfirmation(editor)}>核对</button>
                        </div>
                      : <button type="button" disabled={busy || Boolean(editor) || Boolean(confirmation)}
                          onClick={() => startEdit(item)}>编辑</button>}
                  </td>
                </tr>
              })}
            </tbody>
          </table>
        </div>
      </section>
    })}
  </section>
}
