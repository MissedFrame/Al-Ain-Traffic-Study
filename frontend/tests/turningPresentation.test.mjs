import assert from 'node:assert/strict'
import test from 'node:test'
import { draftFromConfiguration, emptyTurningDraft, reconcileTurningWrite, turningCount, turningInput, turningScopeMatches, turningWriteRequiresReconciliation } from '../src/turningPresentation.ts'

function validDraft() {
  const draft = emptyTurningDraft()
  draft.name = 'Test-only junction'
  draft.peakStep = '15'
  draft.approaches.north = { included: true, label: 'North road', startX: '0.2', startY: '0.2', endX: '0.8', endY: '0.2', direction: 'negative_to_positive' }
  draft.approaches.south = { included: true, label: 'South road', startX: '0.2', startY: '0.8', endX: '0.8', endY: '0.8', direction: 'positive_to_negative' }
  draft.routes['north:south'] = 'through'
  return draft
}

test('blank geometry never fabricates gates, directions or routes and uses the confirmed rolling policy', () => {
  const draft = emptyTurningDraft()
  assert.equal(draft.peakStep, '15')
  assert.ok(Object.values(draft.approaches).every((a) => !a.included && a.direction === '' && a.startX === ''))
  assert.deepEqual(draft.routes, {})
  assert.deepEqual([draft.amStart, draft.amEnd, draft.pmStart, draft.pmEnd], ['07:00', '09:00', '16:00', '19:00'])
  assert.throws(() => turningInput(draft))
})

test('peak stepping is mandatory, and both explicit policies retain editable local periods', () => {
  const draft = validDraft()
  draft.peakStep = ''
  assert.throws(() => turningInput(draft), /explicitly/)
  for (const policy of ['15', '60']) {
    draft.peakStep = policy
    draft.amStart = '06:30'; draft.amEnd = '08:45'
    const input = turningInput(draft)
    assert.equal(input.peak_step_minutes, Number(policy))
    assert.deepEqual(input.peak_periods.am, { start: '06:30', end: '08:45' })
  }
  draft.pmEnd = '15:00'
  assert.throws(() => turningInput(draft), /PM/)
})

test('route submission is explicit, excludes U-turns and ignores removed approaches without destroying the draft', () => {
  const draft = validDraft()
  draft.routes['north:north'] = 'left'
  draft.routes['east:south'] = 'right'
  assert.deepEqual(turningInput(draft).routes, [{ from_approach: 'north', to_approach: 'south', turn: 'through' }])
  assert.equal(draft.routes['east:south'], 'right')
  delete draft.routes['north:south']
  assert.throws(() => turningInput(draft), /at least one explicit/)
  draft.approaches.south.included = false
  assert.throws(() => turningInput(draft), /two and four/)
})

test('normalized gates reject missing, nonfinite, short and out-of-range geometry', () => {
  for (const value of ['', 'NaN', 'Infinity', '-0.1', '1.1']) {
    const draft = validDraft(); draft.approaches.north.startX = value
    assert.throws(() => turningInput(draft), /finite coordinates/)
  }
  const draft = validDraft(); draft.approaches.north.endX = '.2'
  assert.throws(() => turningInput(draft), /0.01/)
})

test('road labels and server parameter limits are checked without mutating the draft', () => {
  const draft = validDraft()
  draft.approaches.north.label = 'x'.repeat(81)
  assert.throws(() => turningInput(draft), /1–80/)
  draft.approaches.north.label = ' North road '
  draft.gap = '5'; draft.traversal = '1'
  assert.throws(() => turningInput(draft), /at least/)
  draft.traversal = '120'; draft.gap = '5.01'
  assert.throws(() => turningInput(draft), /between 0.05 and 5/)
  draft.gap = '.5'
  assert.equal(turningInput(draft).approaches[0].label, 'North road')
  assert.equal(draft.approaches.north.label, ' North road ')
})

test('copying an immutable revision preserves its semantics and explicit peak policy', () => {
  const input = turningInput(validDraft())
  const item = { name: input.name, config: { ...input, timezone_name: 'Asia/Dubai' } }
  assert.deepEqual(turningInput(draftFromConfiguration(item)), input)
})

test('unobserved and unavailable candidates differ from observed zero', () => {
  assert.equal(turningCount('none', 0), '—')
  assert.equal(turningCount('partial', null), '—')
  assert.equal(turningCount('partial', 0), '0')
  assert.equal(turningCount('partial', 6), '6')
})

test('camera, configuration and day must all match before displaying a response', () => {
  const totals = { configuration: { camera_id: 'inactive-camera', id: 'revision-a' }, date: '2026-11-10' }
  assert.equal(turningScopeMatches(totals, 'inactive-camera', 'revision-a', '2026-11-10'), true)
  assert.equal(turningScopeMatches(totals, 'active-camera', 'revision-a', '2026-11-10'), false)
  assert.equal(turningScopeMatches(totals, 'inactive-camera', 'revision-b', '2026-11-10'), false)
  assert.equal(turningScopeMatches(totals, 'inactive-camera', 'revision-a', '2026-11-09'), false)
})

test('periods use quarter-hour boundaries and at least 60 minutes; midnight end is valid', () => {
  const draft = validDraft()
  for (const [start, end] of [['07:01', '09:00'], ['07:00', '07:45'], ['23:15', '24:01'], ['24:00', '24:00'], ['16:00', '15:00']]) {
    draft.amStart = start; draft.amEnd = end
    assert.throws(() => turningInput(draft), /quarter-hour.*at least 60/)
  }
  draft.amStart = '23:00'; draft.amEnd = '24:00'
  assert.deepEqual(turningInput(draft).peak_periods.am, { start: '23:00', end: '24:00' })
})

test('only fresh matching camera state reconciles an uncertain create or enabled write', () => {
  const input = turningInput(validDraft())
  const intent = { cameraId: 'camera', kind: 'create', input, previousIds: ['old'] }
  const old = { id: 'old', camera_id: 'camera', name: input.name, enabled: true, config: { ...input } }
  const item = { ...old, id: 'new' }
  const catalog = { camera_id: 'camera', items: [old] }
  assert.equal(reconcileTurningWrite(intent, catalog), null)
  assert.equal(reconcileTurningWrite(intent, { ...catalog, items: [item] }), item)
  assert.equal(reconcileTurningWrite(intent, { camera_id: 'other-camera', items: [item] }), null)
  assert.equal(reconcileTurningWrite(intent, { ...catalog, items: [{ ...item, config: { ...item.config, peak_step_minutes: 60 } }] }), null)
  const enabled = { cameraId: 'camera', kind: 'enabled', configurationId: 'new', enabled: false }
  assert.equal(reconcileTurningWrite(enabled, { ...catalog, items: [item] }), null)
  assert.equal(reconcileTurningWrite(enabled, { ...catalog, items: [{ ...item, enabled: false }] }).id, 'new')
})

test('transport failures and 5xx writes require reconciliation while explicit 422 rejects remain editable', () => {
  assert.equal(turningWriteRequiresReconciliation(false, false), false)
  assert.equal(turningWriteRequiresReconciliation(true, true), false)
  assert.equal(turningWriteRequiresReconciliation(true, false), true)
  assert.equal(turningWriteRequiresReconciliation(true, false, 503), true)
  assert.equal(turningWriteRequiresReconciliation(true, false, 408), true)
  assert.equal(turningWriteRequiresReconciliation(true, false, 422), false)
})
