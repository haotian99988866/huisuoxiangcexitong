import test from 'node:test'
import assert from 'node:assert/strict'
import { groupKtvPriceLines } from './ktvPricing.js'

test('groups recognizable KTV terms without changing or dropping the source text', () => {
  const lines = [
    '名玺ktv消费明细',
    '1: 点任意酒水套餐免房费低消，服务费50＄',
    '2：轩尼诗xo活动买二送一',
    '4: 酒水一律不存',
    '5：定房时请及时报业务名，准确发放酒水提成',
    '7：大房开房定食：288＄',
    '9：403vip泡澡房 最低消费628',
    '其他未识别的价格说明',
  ]
  const result = groupKtvPriceLines(lines)
  assert.deepEqual(result.intro, [lines[0]])
  assert.deepEqual(result.groups.map(group => [group.title, group.lines]), [
    ['套餐优惠', [lines[1], lines[2]]],
    ['包房消费', [lines[5], lines[6]]],
    ['预订须知', [lines[3], lines[4]]],
    ['其他说明', [lines[7]]],
  ])
})

test('keeps new or unrecognized wording visible without guessing its category', () => {
  const result = groupKtvPriceLines(['特殊节假日价格以现场为准', '临时补充一条'])
  assert.deepEqual(result, {
    intro: [],
    groups: [{ title: '其他说明', lines: ['特殊节假日价格以现场为准', '临时补充一条'] }],
  })
  assert.deepEqual(groupKtvPriceLines([]), { intro: [], groups: [] })
})
