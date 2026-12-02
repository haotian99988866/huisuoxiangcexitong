import test from 'node:test'
import assert from 'node:assert/strict'
import { isLegacyModelCategory, isLegacyModelItem, modelMediaPath, modelPhotoId, requestModelPhoto } from './modelPhotos.js'

test('旧成人目录的模特分类及作品不会显示', () => {
  assert.equal(isLegacyModelCategory({ id: '4474230570' }), true)
  assert.equal(isLegacyModelCategory({ name: '模特私拍' }), true)
  assert.equal(isLegacyModelCategory({ id: '4345293784', name: '日本高清AV' }), false)
  assert.equal(isLegacyModelItem({ id: '4474230570:12' }), true)
  assert.equal(isLegacyModelItem({ category: '模特私拍' }), true)
  assert.equal(isLegacyModelItem({ url: 'https://t.me/jpmtTG/123' }), true)
  assert.equal(isLegacyModelItem({ id: '4345293784:12', category: '日本高清AV' }), false)
})

test('详情编号及后端相对媒体路径', () => {
  assert.equal(modelPhotoId('123'), 123)
  for (const value of ['0', '-1', '1/2', '1.5', '01', '9007199254740992']) assert.equal(modelPhotoId(value), null)
  assert.equal(modelMediaPath('/api', 'model-photos/12/media/0?thumb=1', 2), '/api/model-photos/12/media/0?thumb=1&r=2')
  assert.equal(modelMediaPath('https://example.test/api', '/model-photos/12/media/0'), 'https://example.test/api/model-photos/12/media/0')
})

test('详情请求使用约定 action、数字编号并处理不存在和异常响应', async () => {
  const signal = new AbortController().signal
  const data = { id: 12, media: [{ type: 'photo', url: 'model-photos/12/media/0' }] }
  const fetcher = async (url, options) => {
    assert.equal(url, '/api/webhook')
    assert.deepEqual(JSON.parse(options.body), { action: 'get_model_photo', id: 12 })
    assert.equal(options.signal, signal)
    assert.equal(options.headers['X-Tenant'], 'test')
    return { ok: true, json: async () => data }
  }
  assert.deepEqual(await requestModelPhoto(fetcher, '/api', { 'X-Tenant': 'test' }, 12, signal), data)
  await assert.rejects(requestModelPhoto(async () => ({ status: 404, ok: false, json: async () => ({}) }), '/api', {}, 12), /作品不存在/)
  await assert.rejects(requestModelPhoto(async () => ({ ok: true, json: async () => ({}) }), '/api', {}, 12), /格式无效/)
  await assert.rejects(requestModelPhoto(async () => ({ status: 503, ok: false, json: async () => ({ message: '稍后重试' }) }), '/api', {}, 12), /稍后重试/)
})
