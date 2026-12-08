import test from 'node:test'
import assert from 'node:assert/strict'
import { deliveryArchivePath, findArchivePerson } from './deliveryArchiveLink.js'

test('archive links open the exact delivery category, album and person', () => {
  for (const venue of [7, 8, 9]) {
    assert.equal(deliveryArchivePath(`archive_${venue}_42`),
      `/?module=delivery&venue=${venue}&album=1&person=42`)
  }
})

test('unsupported categories and invalid identifiers do not become archive routes', () => {
  for (const param of [
    undefined, '', 'delivery', 'staff_4_42', 'archive_10_42',
    'archive_7_0', 'archive_7_-1', 'archive_7_01',
    'archive_7_9007199254740992', 'archive_7_42&admin=1',
  ]) {
    assert.equal(deliveryArchivePath(param), null, String(param))
  }
})

test('only an exact public personnel entry can be opened', () => {
  const person = { id: 42, media: [{ id: 1, type: 'photo' }] }
  const people = [person, { id: 'm7', provisional: true }, { id: 43, provisional: true }]
  assert.equal(findArchivePerson(people, '42'), person)
  for (const id of ['41', '43', 'm7', '042', '', undefined]) {
    assert.equal(findArchivePerson(people, id), null)
  }
})
