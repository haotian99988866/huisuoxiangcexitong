import test from 'node:test'
import assert from 'node:assert/strict'
import { subscriptionDisplay } from './customerSubscriptionDisplay.js'

const ready = { authenticated: true, tenant: false, corrupt: false, refreshing: false, busy: null }

test('preserves the published-person restriction while allowing cancellation and pending recovery', () => {
  const state = { published_at: '2026-12-05', available: true, subscribed: false }
  assert.equal(subscriptionDisplay({ ...ready, state }).visible, false)
  assert.equal(subscriptionDisplay({ ...ready, state: { ...state, subscribed: true } }).visible, true)
  assert.equal(subscriptionDisplay({ ...ready, state, pending: {} }).visible, true)
  assert.equal(subscriptionDisplay({ ...ready, onDuty: true }).visible, false)
})

test('explains unavailable subscription states without treating missing data as authorization', () => {
  assert.match(subscriptionDisplay({ ...ready, authenticated: false }).reason, /Telegram/)
  assert.match(subscriptionDisplay({ ...ready, authenticated: false, tenant: true }).reason, /当前入口/)
  assert.match(subscriptionDisplay({ ...ready, corrupt: true }).reason, /核对/)
  assert.match(subscriptionDisplay({ ...ready }).reason, /核对/)
  assert.match(subscriptionDisplay({ ...ready, loaded: true }).reason, /暂不可用/)
  assert.match(subscriptionDisplay({ ...ready, state: { available: false } }).reason, /未开放/)
  assert.equal(subscriptionDisplay({ ...ready, state: { available: true } }).reason, '')
})
