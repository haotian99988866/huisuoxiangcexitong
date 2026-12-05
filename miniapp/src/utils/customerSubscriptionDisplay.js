export function subscriptionDisplay({ state, pending, onDuty, authenticated, tenant, corrupt, refreshing, busy, loaded }) {
  const published = state ? Boolean(state.published_at) : Boolean(onDuty)
  if (published && !state?.subscribed && !pending) return { visible: false, reason: '' }
  if (tenant) return { visible: true, reason: '当前入口暂不支持订阅。' }
  if (!authenticated) return { visible: true, reason: '请从 Telegram 主入口打开后订阅。' }
  if (corrupt) return { visible: true, reason: '订阅状态需要核对。' }
  if (busy !== null) return { visible: true, reason: '订阅操作处理中。' }
  if (refreshing || (!loaded && !state)) return { visible: true, reason: '正在核对订阅状态。' }
  if (!state) return { visible: true, reason: '该人员订阅状态暂不可用。' }
  if (!pending && !state.subscribed && !state.available) {
    return { visible: true, reason: '该人员暂未开放出勤提醒。' }
  }
  return { visible: true, reason: '' }
}
