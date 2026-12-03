import test from 'node:test'
import assert from 'node:assert/strict'
import { botServiceRoutes, modules } from './modules.js'

test('home menu Mini App links resolve to their intended pages', () => {
  const routes = {
    venue: '/?module=venue',
    delivery: '/?module=delivery',
    hotels: '/hotels',
    movies: '/movies',
    short_dramas: '/short-dramas',
    music: '/music',
    announcements: '/announcements',
    membership: '/membership',
    phone: '/phone-topup',
    recharge: '/recharge',
    personal: '/personal',
    services: '/services',
    subscriptions: '/subscriptions',
    villas: '/services/villas',
    apartments: '/services/apartments',
    rentals: '/services/rentals',
  }
  for (const [param, path] of Object.entries(routes)) {
    const targets = [...modules, ...botServiceRoutes].filter(item => item.startParam === param)
    assert.equal(targets.length, 1, param)
    assert.equal(targets[0].path, path, param)
    assert.ok(!targets[0].adminOnly, param)
  }
})

test('adult service links reach the existing age-confirmation routes', () => {
  for (const [param, path] of Object.entries({
    adult_videos: '/services/adult',
    model_photos: '/model-photos',
  })) {
    const targets = [...modules, ...botServiceRoutes].filter(item => item.startParam === param)
    assert.deepEqual(targets.map(item => item.path), [path])
  }
})
