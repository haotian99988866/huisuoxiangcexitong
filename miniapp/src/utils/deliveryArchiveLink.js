export function deliveryArchivePath(param) {
  const match = /^archive_(7|8|9)_([1-9]\d{0,15})$/.exec(param || '')
  if (!match || !Number.isSafeInteger(Number(match[2]))) return null
  return `/?module=delivery&venue=${match[1]}&album=1&person=${match[2]}`
}

export function findArchivePerson(people, id) {
  if (!/^[1-9]\d{0,15}$/.test(id || '') || !Number.isSafeInteger(Number(id))) return null
  return people.find(person => !person.provisional && String(person.id) === id) || null
}
