'use strict'

const test = require('node:test')
const assert = require('node:assert/strict')
const page = require('../labelling_page.js')

const order = ['t3', 't1', 'constructor', 't2']
const columns = ['track_id', 'capture_class', 'status', 'ambiguity_reason', 'note']
const statuses = { classified: 'reviewed', not_applicable: 'not_applicable', unresolved: 'unresolved' }
const rules = {
  classCodes: ['CAR', 'BUS', 'RIGID_TRUCK_2_AXLE'],
  ambiguityReasons: ['occlusion', 'blur'],
  classifiedStatuses: ['adjudicated', 'reviewed'],
  unclassifiedStatuses: ['not_applicable', 'unresolved'],
  statuses,
}
const bindings = {
  class_keys: { 1: 'CAR', 2: 'BUS', x: 'RIGID_TRUCK_2_AXLE' },
  reason_keys: { a: 'occlusion', b: 'blur' },
  not_applicable_key: 'n', unresolved_key: 'u', undo_key: 'z', export_key: 'e', all_views_key: 'v',
}
const noModifiers = { control: false, alt: false, meta: false }
const car = page.labelForClass({ captureClass: 'CAR', statuses })
const bus = page.labelForClass({ captureClass: 'BUS', statuses })

function press({ state, key, mode = 'label', repeat = false, modifiers = noModifiers }) {
  const action = page.actionForKey({ key, modifiers, repeat, mode, bindings })
  return page.applyAction({ state, action, order, statuses })
}

function labelled({ labels }) {
  return labels.reduce((state, label) => page.applyLabel({ state, order, label }), page.initialState())
}

test('labelling records the class against the shown track and advances to the next', () => {
  const state = press({ state: page.initialState(), key: '1' })
  assert.deepEqual(state.labels, { t3: { capture_class: 'CAR', status: 'reviewed', ambiguity_reason: '' } })
  assert.equal(state.position, 1)
})

test('not a vehicle and cannot tell produce the two unclassified statuses', () => {
  const afterNotApplicable = press({ state: page.initialState(), key: 'N' })
  assert.deepEqual(afterNotApplicable.labels.t3, { capture_class: '', status: 'not_applicable', ambiguity_reason: '' })
  const asking = page.actionForKey({ key: 'u', modifiers: noModifiers, repeat: false, mode: 'label', bindings })
  assert.deepEqual(asking, { type: 'askReason' })
  assert.equal(page.applyAction({ state: afterNotApplicable, action: asking, order, statuses }), afterNotApplicable)
  const afterReason = press({ state: afterNotApplicable, key: 'b', mode: 'reason' })
  assert.deepEqual(afterReason.labels.t1, { capture_class: '', status: 'unresolved', ambiguity_reason: 'blur' })
  assert.equal(afterReason.position, 2)
})

test('while a reason is being chosen, class keys do nothing and Escape cancels', () => {
  const read = ({ key }) => page.actionForKey({ key, modifiers: noModifiers, repeat: false, mode: 'reason', bindings })
  assert.deepEqual(read({ key: '1' }), { type: 'none' })
  assert.deepEqual(read({ key: 'n' }), { type: 'none' })
  assert.deepEqual(read({ key: 'z' }), { type: 'none' })
  assert.deepEqual(read({ key: 'Escape' }), { type: 'cancelReason' })
  assert.deepEqual(read({ key: 'a' }), { type: 'reason', ambiguityReason: 'occlusion' })
})

test('a layout that types other scripts labels by the physical key, and a Latin layout by the character', () => {
  const read = ({ key, code, mode }) => page.actionForKey({ key, code, modifiers: noModifiers, repeat: false, mode, bindings })
  assert.deepEqual(read({ key: '٢', code: 'Digit2', mode: 'label' }), { type: 'class', captureClass: 'BUS' })
  assert.deepEqual(read({ key: '١', code: 'Numpad1', mode: 'label' }), { type: 'class', captureClass: 'CAR' })
  assert.deepEqual(read({ key: 'ى', code: 'KeyN', mode: 'label' }), { type: 'notApplicable' })
  assert.deepEqual(read({ key: 'ش', code: 'KeyA', mode: 'reason' }), { type: 'reason', ambiguityReason: 'occlusion' })
  assert.deepEqual(read({ key: 'n', code: 'KeyB', mode: 'label' }), { type: 'notApplicable' })
  assert.deepEqual(read({ key: '!', code: 'Digit1', mode: 'label' }), { type: 'none' })
  assert.deepEqual(read({ key: 'é', code: 'Digit2', mode: 'label' }), { type: 'class', captureClass: 'BUS' })
  assert.deepEqual(read({ key: 'ArrowLeft', code: 'ArrowLeft', mode: 'label' }), { type: 'move', offset: -1 })
})

test('a held key never labels, but held arrows keep moving', () => {
  const start = page.initialState()
  assert.equal(press({ state: start, key: '1', repeat: true }), start)
  assert.equal(press({ state: start, key: 'n', repeat: true }), start)
  assert.equal(press({ state: start, key: 'a', mode: 'reason', repeat: true }), start)
  assert.equal(press({ state: start, key: 'ArrowRight', repeat: true }).position, 1)
})

test('browser shortcuts are left alone, except undo', () => {
  const start = labelled({ labels: [car] })
  assert.equal(press({ state: start, key: '1', modifiers: { ...noModifiers, control: true } }), start)
  assert.equal(press({ state: start, key: '1', modifiers: { ...noModifiers, alt: true } }), start)
  assert.equal(press({ state: start, key: 'r', modifiers: { ...noModifiers, meta: true } }), start)
  assert.deepEqual(press({ state: start, key: 'z', modifiers: { ...noModifiers, control: true } }).labels, {})
})

test('only the three labelling actions are guarded as labels', () => {
  const kinds = ['class', 'notApplicable', 'reason', 'move', 'undo', 'askReason', 'export', 'none']
  assert.deepEqual(kinds.filter((type) => page.isLabelAction({ action: { type } })), ['class', 'notApplicable', 'reason'])
})

test('back and forward stay inside the list, and the position after the last track is the end screen', () => {
  let state = press({ state: page.initialState(), key: 'ArrowLeft' })
  assert.equal(state.position, 0)
  for (let step = 0; step < 9; step += 1) state = press({ state, key: 'ArrowRight' })
  assert.equal(state.position, order.length)
  assert.equal(press({ state, key: '1' }), state)
  assert.equal(press({ state, key: 'Delete' }), state)
})

test('space jumps to the first track without a label', () => {
  const skipped = page.moveTo({ state: labelled({ labels: [car] }), order, position: 3 })
  const relabelled = press({ state: skipped, key: '2' })
  assert.equal(relabelled.position, 4)
  assert.equal(press({ state: relabelled, key: ' ' }).position, 1)
  assert.equal(press({ state: labelled({ labels: [car, car, car, car] }), key: ' ' }).position, order.length)
})

test('undo restores the previous label and returns to that track', () => {
  const first = labelled({ labels: [car] })
  const revisited = page.moveTo({ state: first, order, position: 0 })
  const changed = press({ state: revisited, key: '2' })
  assert.deepEqual(changed.labels.t3, bus)
  const undone = press({ state: changed, key: 'z' })
  assert.deepEqual(undone.labels.t3, car)
  assert.equal(undone.position, 0)
  const empty = press({ state: undone, key: 'Z' })
  assert.deepEqual(empty.labels, {})
  assert.equal(empty.position, 0)
  assert.equal(press({ state: empty, key: 'z' }), empty)
})

test('clearing a label stays on the track and can be undone', () => {
  const revisited = page.moveTo({ state: labelled({ labels: [car] }), order, position: 0 })
  const cleared = press({ state: revisited, key: 'Delete' })
  assert.deepEqual(cleared.labels, {})
  assert.equal(cleared.position, 0)
  assert.deepEqual(press({ state: cleared, key: 'z' }).labels.t3, car)
  assert.equal(press({ state: cleared, key: 'Delete' }), cleared)
})

test('a track named like an inherited property starts without a label', () => {
  const state = page.initialState()
  assert.equal(page.labelOf({ state, trackId: 'constructor' }), null)
  assert.equal(page.noteOf({ state, trackId: 'toString' }), '')
  assert.equal(page.firstUnlabelledPosition({ state: labelled({ labels: [car, car] }), order }), 2)
})

test('the summary counts every class, including classes not yet used', () => {
  const blurred = page.labelForUnresolved({ ambiguityReason: 'blur', statuses })
  const state = labelled({ labels: [car, page.labelForNotApplicable({ statuses }), blurred, car] })
  assert.deepEqual(page.summarise({ state, order, classCodes: rules.classCodes, statuses }), {
    total: 4, labelled: 4, notApplicable: 1, unresolved: 1, countsByClass: { CAR: 2, BUS: 0, RIGID_TRUCK_2_AXLE: 0 },
  })
})

test('export writes the contract columns for labelled tracks only, in the shown order', () => {
  let state = labelled({ labels: [car, page.labelForUnresolved({ ambiguityReason: 'occlusion', statuses })] })
  state = page.setNote({ state, trackId: 't1', note: '  behind a "big" truck, mostly ' })
  state = page.setNote({ state, trackId: 't2', note: 'note on a track without a label' })
  assert.equal(page.exportCsv({ state, order, columns }),
    'track_id,capture_class,status,ambiguity_reason,note\r\n'
    + 't3,CAR,reviewed,,\r\n'
    + 't1,,unresolved,occlusion,"behind a ""big"" truck, mostly"\r\n')
})

test('an emptied note leaves no trace', () => {
  const noted = page.setNote({ state: page.initialState(), trackId: 't1', note: 'shadow' })
  const state = page.setNote({ state: noted, trackId: 't1', note: '' })
  assert.deepEqual(state.notes, {})
})

test('the parser reads quoted commas, quotes, line breaks, a byte order mark and bare line feeds', () => {
  assert.deepEqual(page.parseCsv({ text: '\uFEFFa,b\r\n"1,5","say ""hi"""\n"two\r\nlines",\n\n' }),
    [['a', 'b'], ['1,5', 'say "hi"'], ['two\r\nlines', '']])
  assert.deepEqual(page.parseCsv({ text: 'a,b\r\nlast,row' }), [['a', 'b'], ['last', 'row']])
  assert.deepEqual(page.parseCsv({ text: '' }), [])
  assert.throws(() => page.parseCsv({ text: 'a\r\n"open' }), /quoted field/)
})

test('an exported sheet imports into an empty page as the same labels and notes, with nothing left to export', () => {
  const blurred = page.labelForUnresolved({ ambiguityReason: 'blur', statuses })
  let source = labelled({ labels: [car, page.labelForNotApplicable({ statuses }), blurred] })
  source = page.setNote({ state: source, trackId: 't1', note: 'shadow, not a car\nsecond line' })
  const text = page.exportCsv({ state: source, order, columns })
  const { state, importedCount, overwrittenCount } = page.importCsv({ state: page.initialState(), text, order, columns, rules })
  assert.deepEqual(state.labels, source.labels)
  assert.deepEqual(state.notes, source.notes)
  assert.deepEqual([importedCount, overwrittenCount, state.position], [3, 0, 3])
  assert.equal(page.exportCsv({ state, order, columns }), text)
  assert.equal(page.hasUnexportedLabels({ state, order, columns }), false)
})

test('import keeps labels the file does not mention, reports the ones it replaces, and undoes as one step', () => {
  let existing = labelled({ labels: [car, car] })
  existing = page.setNote({ state: existing, trackId: 't3', note: 'kept until replaced' })
  const text = 'track_id,capture_class,status,ambiguity_reason,note\r\nt3,BUS,adjudicated,,\r\nt2,CAR,reviewed,,far lane\r\n'
  const { state, importedCount, overwrittenCount } = page.importCsv({ state: existing, text, order, columns, rules })
  assert.deepEqual([importedCount, overwrittenCount], [2, 1])
  assert.deepEqual(state.labels.t3, { capture_class: 'BUS', status: 'adjudicated', ambiguity_reason: '' })
  assert.deepEqual(state.labels.t1, car)
  assert.deepEqual(state.notes, { t2: 'far lane' })
  assert.equal(state.position, 2)
  assert.equal(page.hasUnexportedLabels({ state, order, columns }), true)
  const undone = page.undo({ state })
  assert.deepEqual(undone.labels, existing.labels)
  assert.deepEqual(undone.notes, existing.notes)
})

test('import rejects every row the contract loader rejects, and changes nothing', () => {
  const header = columns.join(',') + '\r\n'
  const rejected = [
    ['track_id,capture_class\r\nt1,CAR\r\n', /Label columns must be/],
    ['', /Label columns must be/],
    [header + 't1,LORRY,reviewed,,\r\n', /Row 2: unknown capture class "LORRY"/],
    [header + 't1,CAR,unresolved,occlusion,\r\n', /carries no capture class/],
    [header + 't1,CAR,reviewed,occlusion,\r\n', /carries no ambiguity reason/],
    [header + 't1,,unresolved,,\r\n', /needs a listed ambiguity reason/],
    [header + 't1,CAR,draft,,\r\n', /unknown status "draft"/],
    [header + 't9,CAR,reviewed,,\r\n', /unknown track "t9"/],
    [header + 't1,CAR,reviewed,,\r\nt1,BUS,reviewed,,\r\n', /Row 3: more than one label/],
    [header + 't1,CAR,reviewed\r\n', /expected 5 columns/],
  ]
  for (const [text, pattern] of rejected)
    assert.throws(() => page.importCsv({ state: page.initialState(), text, order, columns, rules }), pattern)
})

test('export state is tracked by content, so undoing back to the exported sheet clears the reminder', () => {
  const state = labelled({ labels: [car] })
  assert.equal(page.hasUnexportedLabels({ state: page.initialState(), order, columns }), false)
  assert.equal(page.hasUnexportedLabels({ state, order, columns }), true)
  const exported = page.markExported({ state, csv: page.exportCsv({ state, order, columns }) })
  assert.equal(page.hasUnexportedLabels({ state: exported, order, columns }), false)
  const more = press({ state: exported, key: '2' })
  assert.equal(page.hasUnexportedLabels({ state: more, order, columns }), true)
  assert.equal(page.hasUnexportedLabels({ state: press({ state: more, key: 'z' }), order, columns }), false)
})

test('saved progress survives a reload', () => {
  let state = labelled({ labels: [car, page.labelForUnresolved({ ambiguityReason: 'blur', statuses })] })
  state = page.setNote({ state, trackId: 't2', note: 'look again' })
  state = page.markExported({ state, csv: 'earlier export' })
  const restored = page.restoreState({ serialised: page.serialiseState({ state }), order, rules })
  assert.deepEqual(restored, { state: { ...state, undoStack: [] }, droppedCount: 0, unreadable: false })
})

test('saved progress that does not fit this dataset is dropped and counted, never guessed', () => {
  const serialised = JSON.stringify({
    version: 1, position: 99,
    labels: { t3: car, gone: car, t1: { capture_class: 'LORRY', status: 'reviewed', ambiguity_reason: '' }, t2: null },
    notes: { gone: 'old', t3: 'kept', t1: 7 },
  })
  const { state, droppedCount, unreadable } = page.restoreState({ serialised, order, rules })
  assert.deepEqual(state.labels, { t3: car })
  assert.deepEqual(state.notes, { t3: 'kept' })
  assert.deepEqual([droppedCount, unreadable, state.position], [3, false, order.length])
})

test('nothing saved starts fresh, and unreadable storage is reported', () => {
  assert.deepEqual(page.restoreState({ serialised: null, order, rules }),
    { state: page.initialState(), droppedCount: 0, unreadable: false })
  for (const serialised of ['{', '[]', 'null', '{"version":2,"labels":{},"notes":{}}', '{"version":1,"labels":[],"notes":{}}'])
    assert.equal(page.restoreState({ serialised, order, rules }).unreadable, true)
})

test('progress is stored separately per dataset build and labeller', () => {
  const own = { datasetId: 'clip', datasetFingerprint: 'abc', labeller: 'owner' }
  const others = [{ ...own, labeller: 'second' }, { ...own, datasetId: 'other' }, { ...own, datasetFingerprint: 'def' }]
  const keys = [own, ...others].map(page.storageKey)
  assert.equal(keys[0], 'benchmark-labelling:1:clip:abc:owner')
  assert.equal(new Set(keys).size, 4)
})

test('progress saved for an earlier build of the same dataset and labeller is recognised, and nothing else', () => {
  const own = { datasetId: 'clip', datasetFingerprint: 'abc', labeller: 'owner' }
  const other = ({ candidate }) => page.isOtherBuildKey({ candidate, ...own })
  assert.equal(other({ candidate: 'benchmark-labelling:1:clip:def:owner' }), true)
  for (const candidate of ['benchmark-labelling:1:clip:abc:owner', 'benchmark-labelling:1:clip:def:second',
    'benchmark-labelling:1:other:def:owner', 'benchmark-labelling:2:clip:def:owner',
    'benchmark-labelling:1:clip:def:owner:set-aside', 'unrelated'])
    assert.equal(other({ candidate }), false)
  assert.equal(page.savedLabelCount({ serialised: '{"labels":{"t1":{},"t2":{}}}' }), 2)
  for (const serialised of ['{', 'null', '{"labels":"abc"}', '{"labels":null}', '{}'])
    assert.equal(page.savedLabelCount({ serialised }), 0)
})

test('a long track shows a fixed number of views spread from its first to its last', () => {
  assert.deepEqual(page.spreadViewIndices({ viewCount: 3, limit: 6 }), [0, 1, 2])
  assert.deepEqual(page.spreadViewIndices({ viewCount: 6, limit: 6 }), [0, 1, 2, 3, 4, 5])
  assert.deepEqual(page.spreadViewIndices({ viewCount: 7, limit: 6 }), [0, 1, 2, 4, 5, 6])
  assert.deepEqual(page.spreadViewIndices({ viewCount: 23, limit: 6 }), [0, 4, 9, 13, 18, 22])
  for (let viewCount = 7; viewCount <= 96; viewCount += 1) {
    const indices = page.spreadViewIndices({ viewCount, limit: 6 })
    assert.deepEqual([indices.length, new Set(indices).size, indices[0], indices[5]], [6, 6, 0, viewCount - 1])
  }
})

test('the view grid holds every view of a track, in one row while they fit', () => {
  assert.deepEqual([1, 6, 7, 23, 96].map((viewCount) => page.stageColumns({ viewCount, limit: 6 })), [1, 6, 6, 10, 20])
})

test('the views key switches the view layout and never changes a label', () => {
  const start = labelled({ labels: [car] })
  const action = page.actionForKey({ key: 'V', modifiers: noModifiers, repeat: false, mode: 'label', bindings })
  assert.deepEqual(action, { type: 'toggleViews' })
  assert.equal(page.applyAction({ state: start, action, order, statuses }), start)
  assert.deepEqual(page.actionForKey({ key: 'v', modifiers: noModifiers, repeat: false, mode: 'reason', bindings }), { type: 'none' })
})

test('crop paths are encoded segment by segment so odd file names still load', () => {
  assert.equal(page.cropUrl({ crop: 'crops/t000001/v0.jpg' }), 'crops/t000001/v0.jpg')
  assert.equal(page.cropUrl({ crop: 'crops/t 1/v0 #50%?.jpg' }), 'crops/t%201/v0%20%2350%25%3F.jpg')
})

test('the undo history is bounded', () => {
  let state = page.initialState()
  for (let step = 0; step < 450; step += 1) {
    state = page.applyLabel({ state: page.moveTo({ state, order, position: 0 }), order, label: car })
  }
  assert.equal(state.undoStack.length, 200)
})
