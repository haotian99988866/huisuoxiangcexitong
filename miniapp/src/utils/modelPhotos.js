export function isLegacyModelCategory(category) {
  return String(category?.id || '') === '4474230570' || category?.name === '模特私拍'
}

export function isLegacyModelItem(item) {
  return item?.category === '模特私拍' || String(item?.id || '').startsWith('4474230570:') ||
    /^https?:\/\/t\.me\/jpmtTG(?:\/|$)/i.test(item?.url || '')
}

export function modelPhotoId(value) {
  if (!/^[1-9]\d*$/.test(value || '')) return null
  const id = Number(value)
  return Number.isSafeInteger(id) ? id : null
}

export function modelMediaPath(base, path, retry = 0) {
  if (!path) return ''
  const url = `${base}/${path.replace(/^\/+/, '')}`
  return retry ? `${url}${url.includes('?') ? '&' : '?'}r=${retry}` : url
}

export async function requestModelPhoto(fetcher, base, headers, id, signal) {
  const response = await fetcher(`${base}/webhook`, {
    method: 'POST', headers: { 'Content-Type': 'application/json', ...headers },
    body: JSON.stringify({ action: 'get_model_photo', id }), signal,
  })
  const payload = await response.json().catch(() => ({}))
  if (response.status === 404) throw new Error('作品不存在')
  if (!response.ok) throw new Error(payload.message || payload.error || '作品加载失败，请重试')
  if (!Array.isArray(payload.media)) throw new Error('作品返回格式无效，请重试')
  return payload
}
