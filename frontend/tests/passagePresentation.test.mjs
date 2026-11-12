import assert from 'node:assert/strict'
import test from 'node:test'
import { lineGeometryError, passageCountText, passageLocalLabel, siteCalendarDate } from '../src/passagePresentation.ts'

test('default date follows the site timezone across the UTC date boundary', () => {
  const now = new Date('2026-11-09T21:30:00Z')
  assert.equal(siteCalendarDate('Asia/Dubai', now), '2026-11-10')
  assert.equal(siteCalendarDate('America/New_York', now), '2026-11-09')
  assert.equal(siteCalendarDate('Pacific/Honolulu', new Date('2026-11-09T01:00:00Z')), '2026-11-08')
})

test('invalid site timezone is rejected instead of silently using browser local time', () => {
  assert.throws(() => siteCalendarDate('Invalid/Timezone'), RangeError)
})

test('unobserved intervals never masquerade as observed zero counts', () => {
  assert.equal(passageCountText('none', 0), '—')
  assert.equal(passageCountText('partial', 0), '0')
  assert.equal(passageCountText('partial', 7), '7')
})

test('repeated local DST hours preserve distinct supplied offsets', () => {
  const before = passageLocalLabel('2026-11-01T01:00:00-04:00')
  const after = passageLocalLabel('2026-11-01T01:00:00-05:00')
  assert.notEqual(before, after)
  assert.equal(before, '2026-11-01 01:00:00-04:00')
  assert.equal(after, '2026-11-01 01:00:00-05:00')
})

test('normalized geometry accepts both directed orientations and rejects invalid input', () => {
  assert.equal(lineGeometryError([0, 0.5], [1, 0.5]), null)
  assert.equal(lineGeometryError([1, 0.5], [0, 0.5]), null)
  assert.ok(lineGeometryError([0.5, 0.5], [0.5, 0.5]))
  for (const value of [NaN, Infinity, -0.1, 1.1]) assert.ok(lineGeometryError([value, 0], [1, 1]))
})

test('line length includes the 0.01 normalized boundary and rejects shorter lines', () => {
  assert.equal(lineGeometryError([0, 0], [0.01, 0]), null)
  assert.equal(lineGeometryError([0, 0], [0.006, 0.008]), null)
  assert.ok(lineGeometryError([0, 0], [0.0099, 0]))
  assert.ok(lineGeometryError([0, 0], [0.006, 0.0079]))
})
