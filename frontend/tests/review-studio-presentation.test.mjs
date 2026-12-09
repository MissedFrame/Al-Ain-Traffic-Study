// Actual presentation TSX at inert JSX/callback boundaries. No ReactDOM,
// computed layout, media decode or real browser acceptance is claimed.
import assert from 'node:assert/strict'
import test from 'node:test'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import vm from 'node:vm'
import { uiModules } from './uiModules.mjs'

const ts = createRequire(import.meta.url)('typescript')
const sourceUrl = new URL('../src/ReviewStudio.tsx', import.meta.url)
const cssUrl = new URL('../src/ReviewStudio.css', import.meta.url)
const jsx = (type, props, key) => ({ type, props: props ?? {}, key })
const Fragment = Symbol('Fragment')
const compiled = ts.transpileModule(readFileSync(sourceUrl, 'utf8'), {
  fileName: 'ReviewStudio.tsx', reportDiagnostics: true,
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
})
assert.equal(compiled.diagnostics?.filter((d) => d.category === ts.DiagnosticCategory.Error).length, 0)
const violations = []
const forbidden = (name) => () => { violations.push(name); throw new Error(`Forbidden presentation boundary: ${name}`) }
let activeBoundary = null
const depsEqual = (a, b) => a !== undefined && b !== undefined && a.length === b.length && a.every((v, i) => Object.is(v, b[i]))
const hooks = {
  useRef(value) { const owner = activeBoundary, i = owner.cursor++; owner.slots[i] ??= { current: value }; return owner.slots[i] },
  useState(value) {
    const owner = activeBoundary, i = owner.cursor++
    owner.slots[i] ??= { value: typeof value === 'function' ? value() : value }
    return [owner.slots[i].value, (next) => {
      const value = typeof next === 'function' ? next(owner.slots[i].value) : next
      if (!Object.is(value, owner.slots[i].value)) { owner.slots[i].value = value; owner.dirty = true }
    }]
  },
  useId() { const owner = activeBoundary, i = owner.cursor++; owner.slots[i] ??= { id: `inert-id-${i}` }; return owner.slots[i].id },
  useMemo(factory, deps) {
    const owner = activeBoundary, i = owner.cursor++
    if (!owner.slots[i] || !depsEqual(owner.slots[i].deps, deps)) owner.slots[i] = { deps, value: factory() }
    return owner.slots[i].value
  },
  useEffect(effect, deps) {
    const owner = activeBoundary, i = owner.cursor++; owner.slots[i] ??= { deps: undefined, cleanup: null }
    if (!depsEqual(owner.slots[i].deps, deps)) owner.effects.push({ i, effect, deps })
  },
}
const module = { exports: {} }
const ui = uiModules({ jsx, jsxs: jsx, Fragment })
vm.runInNewContext(compiled.outputText, {
  module, exports: module.exports,
  require(name) {
    if (Object.hasOwn(ui, name)) return ui[name]
    if (name === 'react') return hooks
    if (name === 'react/jsx-runtime') return { jsx, jsxs: jsx, Fragment }
    if (name === './ReviewStudio.css') return {}
    throw new Error(`Unexpected presentation runtime import: ${name}`)
  },
  fetch: forbidden('fetch'), localStorage: { setItem: forbidden('storage') },
  navigator: { mediaDevices: { getUserMedia: forbidden('camera') } },
}, { filename: sourceUrl.pathname })
const Studio = module.exports.ReviewStudio
assert.equal(typeof Studio, 'function')
function resolve(node) {
  if (Array.isArray(node)) return node.map(resolve)
  if (!node || typeof node !== 'object') return node
  if (typeof node.type === 'function') return resolve(node.type(node.props))
  return { ...node, props: { ...node.props, children: resolve(node.props.children) } }
}
function text(node) {
  if (node === null || node === undefined || typeof node === 'boolean') return ''
  if (Array.isArray(node)) return node.map(text).join('')
  return typeof node === 'object' ? text(node.props?.children) : String(node)
}
function nodes(node, predicate, result = []) {
  if (Array.isArray(node)) { for (const child of node) nodes(child, predicate, result); return result }
  if (!node || typeof node !== 'object') return result
  if (predicate(node)) result.push(node)
  nodes(node.props?.children, predicate, result)
  return result
}
const ID = (digit) => `${digit.repeat(8)}-${digit.repeat(4)}-4${digit.repeat(3)}-8${digit.repeat(3)}-${digit.repeat(12)}`
function item(digit, source, reviewed = false) {
  const target = { track_id: ID(digit), camera_id: ID('7'), session_id: ID('8'),
    source_track_id: source, detector_model_id: ID('9'), target_identity_sha256: digit.repeat(64), observed_label: 'car',
    evidence: null, evidence_unavailable_reason: 'not_retained' }
  return { target, current_review: reviewed ? { study_class: null } : null, head_revision: reviewed ? 1 : 0,
    persisted_passages: source === 2 ? 2 : 0, persisted_turns: source === 2 ? 1 : 0 }
}
function fixture() {
  const calls = []
  const record = (name) => (...args) => calls.push({ name, args })
  const items = [item('1', 2), item('2', 6, true)]
  const props = {
    recording: { title: 'Synthetic test study', sourceLabel: 'Recorded TEST_ONLY clip', dateLabel: 'Declared date',
      durationLabel: '11.9 seconds · partial', statusLabel: 'Complete', selection: jsx('span', { children: 'SOURCE_SELECTION_SLOT' }) },
    metrics: { tracks: 19, crossings: 5, turns: 6, left: 3, through: 2, right: 1,
      crossing_classes: { LV: 2, MV: 0, HV: 0, MC: 0, UNKNOWN: 3 }, provenance: 'Scoped saved summary, not loaded page' },
    media: jsx('div', { children: 'VERIFIED_MEDIA_SLOT' }),
    review: { target: items[0].target, reviewed: false, saved_class: null, head_revision: 0,
      draft: { study_class: null, decision_made: false, actor: '', entry_origin: 'operator_entry', reason: '' },
      locked: false, pending: false, message: null,
      onDraftChange: record('draft'), onPrevious: record('previous'), onNext: record('next'),
      onSaveNext: record('save'), onReconcile: record('reconcile') },
    queue: { items, selected_track_id: items[0].target.track_id, loading: false, next_cursor: 'scoped-next',
      complete: false, total_tracks: 19, reviewed_count: 7, error: null,
      onSelect: record('select'), onLoadMore: record('more') },
    reportAction: { label: 'Prepare report', disabled: false, onClick: record('report') },
    activeView: 'review', onNavigate: record('navigate'), status: jsx('div', { children: 'GLOBAL_STATUS_SLOT' }),
    reviewDetails: jsx('div', { children: 'DETAILS_SLOT' }),
    views: {
      recordings: jsx('div', { children: ['RECORDINGS_VIEW', jsx('span', { children: 'SOURCE_SELECTION_SLOT' })] }),
      results: jsx('div', { children: 'RESULTS_VIEW' }), reports: jsx('div', { children: 'REPORTS_VIEW' }),
    },
  }
  const boundary = { slots: [], effects: [], cursor: 0, dirty: true }
  let tree
  function render() {
    boundary.dirty = true
    let rounds = 0
    while (boundary.dirty) {
      assert.ok(++rounds < 20, 'Presentation hook boundary failed to settle')
      boundary.dirty = false; boundary.cursor = 0; activeBoundary = boundary
      try { tree = resolve(jsx(Studio, props)) } finally { activeBoundary = null }
      for (const node of nodes(tree, (node) => node.props.ref && typeof node.props.ref === 'object')) {
        node.props.ref.current ??= { focus: () => calls.push({ name: 'focus', args: [node.props['aria-label'] ?? node.props.id ?? node.type] }), open: false }
      }
      for (const { i, effect, deps } of boundary.effects.splice(0)) {
        boundary.slots[i].cleanup?.(); boundary.slots[i].deps = deps; boundary.slots[i].cleanup = effect()
      }
    }
    return tree
  }
  return { props, calls, render }
}
function button(tree, label) {
  const found = nodes(tree, (node) => node.type === 'button' &&
    (node.props['aria-label'] === label || text(node) === label))
  assert.equal(found.length, 1, `Expected unique button ${label}`)
  return found[0]
}

test('global progress and crossing-class totals use supplied summary while queue rows preserve reviewed UNKNOWN', () => {
  const h = fixture(), tree = h.render()
  assert.match(text(tree), /7 of 19 reviewed/)
  assert.match(text(tree), /12 awaiting review/)
  assert.match(text(tree), /Showing 2 of 19/)
  const progress = nodes(tree, (node) => node.type === 'progress')
  assert.equal(progress.length, 1); assert.equal(progress[0].props.value, 7); assert.equal(progress[0].props.max, 19)
  const region = nodes(tree, (node) => node.props['aria-label'] === 'Vehicle queue rows')[0]
  const rows = nodes(region, (node) => node.type === 'tbody')[0].props.children
  assert.equal(rows.length, 2)
  assert.match(text(rows[0]), /No decisionUnreviewed/)
  assert.match(text(rows[1]), /Unresolved \(UNKNOWN\)Reviewed/)
  const summary = nodes(tree, (node) => node.props.className === 'review-studio__class-summary')[0]
  const values = nodes(summary, (node) => node.type === 'tr').map((row) => text(row))
  assert.deepEqual(values, ['UNKNOWN (unclassified)3', 'LV2', 'MV0', 'HV0', 'MC0'])
  assert.equal(nodes(tree, (node) => node.type === 'img' || node.type === 'video').length, 0,
    'Presentation must not fabricate media when its supplied slot has none')
})

test('five native radio choices emit only draft patches and UNKNOWN stays an explicit null decision', () => {
  const h = fixture(); let tree = h.render()
  const radios = nodes(tree, (node) => node.type === 'input' && node.props.type === 'radio')
  assert.deepEqual(radios.map((node) => node.props.value), ['LV', 'MV', 'HV', 'MC', 'UNKNOWN'])
  assert.ok(radios.every((node) => node.props.checked === false), 'A fresh draft has no selected choice')
  radios[0].props.onChange(); radios[4].props.onChange()
  assert.deepEqual(h.calls.map((call) => ({ name: call.name, args: JSON.parse(JSON.stringify(call.args)) })),
    [{ name: 'draft', args: [{ study_class: 'LV' }] }, { name: 'draft', args: [{ study_class: null }] }])
  h.props.review.draft.decision_made = true; tree = h.render()
  assert.equal(nodes(tree, (node) => node.type === 'input' && node.props.value === 'UNKNOWN')[0].props.checked, true)
  h.props.review.draft.study_class = 'LV'; tree = h.render()
  assert.equal(nodes(tree, (node) => node.type === 'input' && node.props.value === 'LV')[0].props.checked, true)
  assert.ok(!h.calls.some((call) => call.name === 'save'))
})

test('Save and next exposes required actor and reason then dispatches only a complete declared draft', () => {
  const h = fixture(); let tree = h.render()
  assert.equal(button(tree, 'Save & next').props.disabled, true, 'No untouched draft can be submitted')
  h.props.review.draft.decision_made = true; tree = h.render()
  assert.equal(button(tree, 'Save & next').props.disabled, false, 'Validation must remain discoverable')
  button(tree, 'Save & next').props.onClick(); tree = h.render()
  assert.ok(!h.calls.some((call) => call.name === 'save'))
  assert.match(text(tree), /Enter the declared actor before saving/)
  assert.match(text(tree), /Enter a reason before saving/)
  assert.equal(nodes(tree, (node) => node.type === 'details')[0].props.ref.current.open, true)
  assert.ok(h.calls.some((call) => call.name === 'focus' && call.args[0] === 'input'))
  h.props.review.draft.actor = 'Automated prototype walkthrough'
  h.props.review.draft.entry_origin = 'automated_walkthrough'; tree = h.render()
  button(tree, 'Save & next').props.onClick(); tree = h.render()
  assert.ok(h.calls.some((call) => call.name === 'focus' && call.args[0] === 'textarea'))
  assert.ok(!h.calls.some((call) => call.name === 'save'))
  h.props.review.draft.reason = 'Explicit synthetic test reason'; tree = h.render()
  button(tree, 'Save & next').props.onClick()
  assert.equal(h.calls.filter((call) => call.name === 'save').length, 1)
  assert.equal(nodes(tree, (node) => node.type === 'input' && node.props.maxLength === 120)[0].props.readOnly, true)
})

test('pending and locked states disable mutation and navigation while explicit reconciliation remains available', () => {
  const h = fixture()
  h.props.review.pending = true; h.props.review.message = 'Exact operation outcome is uncertain'
  let tree = h.render()
  assert.equal(button(tree, 'Previous track').props.disabled, true)
  assert.equal(button(tree, 'Next track').props.disabled, true)
  assert.equal(button(tree, 'Review request pending').props.disabled, true)
  assert.equal(button(tree, 'Select track 2').props.disabled, true)
  assert.equal(button(tree, 'Load more tracks').props.disabled, true)
  assert.equal(nodes(tree, (node) => node.type === 'fieldset' && node.props.className === 'review-studio__class-fieldset')[0].props.disabled, true)
  button(tree, 'Review request pending').props.onClick()
  assert.ok(!h.calls.some((call) => call.name === 'save'))
  button(tree, 'Reconcile saved review').props.onClick()
  assert.equal(h.calls.filter((call) => call.name === 'reconcile').length, 1)
  assert.match(text(tree), /Exact operation outcome is uncertain/)
  h.props.review.pending = false; h.props.review.locked = true; tree = h.render()
  assert.equal(button(tree, 'Save & next').props.disabled, true)
  h.props.review.locked = false; h.props.review.target = null; tree = h.render()
  assert.equal(button(tree, 'Save & next').props.disabled, true)
  assert.match(text(tree), /Select a vehicle to review/)
})

test('queue pagination callbacks carry actual target IDs and unavailable summaries stay unknown rather than page totals', () => {
  const h = fixture(); let tree = h.render()
  button(tree, 'Select track 6').props.onClick(); button(tree, 'Load more tracks').props.onClick()
  button(tree, 'Prepare report').props.onClick()
  assert.deepEqual(h.calls.map((call) => ({ name: call.name, args: [...call.args] })),
    [{ name: 'select', args: [h.props.queue.items[1].target.track_id] }, { name: 'more', args: [] }, { name: 'report', args: [] }])
  h.props.queue.error = 'Scoped summary unavailable'; h.props.queue.reviewed_count = null; h.props.queue.total_tracks = null
  for (const key of ['tracks', 'crossings', 'turns', 'left', 'through', 'right', 'crossing_classes']) h.props.metrics[key] = null
  tree = h.render()
  assert.match(text(tree), /Review progress unavailable/)
  assert.match(text(tree), /Scoped summary unavailable/)
  assert.equal(nodes(tree, (node) => node.type === 'progress').length, 0)
  const summary = nodes(tree, (node) => node.props.className === 'review-studio__class-summary')[0]
  assert.deepEqual(nodes(summary, (node) => node.type === 'td').map(text), Array(5).fill('Unknown'))
  Object.assign(h.props.queue, { items: [], next_cursor: null, complete: true, error: null, loaded: true })
  tree = h.render()
  assert.match(text(tree), /No queue tracks loaded/); assert.match(text(tree), /End of queue/)
  assert.equal(nodes(tree, (node) => node.type === 'button' && /^Select track /.test(node.props['aria-label'] ?? '')).length, 0)
})

test('the first failed queue page offers retry while preserving a verified track total without reporting zero rows', () => {
  const h = fixture()
  h.props.operations = { active: false, open: () => {}, content: null }
  Object.assign(h.props.queue, {
    items: [], loaded: false, next_cursor: null, error: 'The track page could not be read.', total_tracks: 1837,
    onRetry: () => h.calls.push({ name: 'retryQueue' }),
  })
  h.props.review.target = null
  let tree = h.render()
  assert.match(text(tree), /Vehicle queue \(1,837 tracks\)/)
  assert.match(text(tree), /Vehicle queue unavailable/)
  assert.doesNotMatch(text(tree), /Showing 0|No queue tracks loaded|End of queue/)
  const retry = button(tree, 'Retry loading tracks')
  assert.equal(retry.props.disabled, false)
  const alert = nodes(tree, (node) => node.props.role === 'alert')[0]
  assert.equal(retry.props['aria-describedby'], alert.props.id)
  retry.props.onClick()
  assert.equal(h.calls.at(-1).name, 'retryQueue')
  h.props.queue.loading = true
  tree = h.render()
  assert.equal(button(tree, 'Retry loading tracks').props.disabled, true)
  assert.match(text(tree), /Loading actual queue tracks/)
})

test('a failed later queue page keeps its loaded rows and offers a single recovery action', () => {
  const h = fixture()
  Object.assign(h.props.queue, {
    loaded: true, error: 'The next page could not be read.',
    onRetry: () => h.calls.push({ name: 'retryQueue' }),
  })
  const tree = h.render()
  assert.match(text(tree), /Track list incomplete/)
  assert.match(text(tree), /Showing 2 of 19/)
  assert.doesNotMatch(text(tree), /Load more tracks|End of queue/)
  assert.equal(button(tree, 'Select track 2').props.disabled, false)
  button(tree, 'Retry loading tracks').props.onClick()
  assert.equal(h.calls.at(-1).name, 'retryQueue')
})

test('a track history failure has its own retry and preserves queue access', () => {
  const h = fixture()
  Object.assign(h.props.review, {
    target: null, historyError: 'Could not load the selected track history.',
    onRetryHistory: () => h.calls.push({ name: 'retryHistory' }),
  })
  let tree = h.render()
  assert.match(text(tree), /Could not load the selected track history/)
  assert.equal(button(tree, 'Save & next').props.disabled, true)
  assert.equal(button(tree, 'Select track 2').props.disabled, false)
  button(tree, 'Retry track history').props.onClick()
  assert.equal(h.calls.at(-1).name, 'retryHistory')
  h.props.review.historyLoading = true
  tree = h.render()
  assert.equal(button(tree, 'Retry track history').props.disabled, true)
  assert.match(text(tree), /Loading track history/)
  assert.equal(button(tree, 'Select track 2').props.disabled, false)
})

test('approved workspace slots remain real and namespaced media styles preserve aspect with responsive and focus intent', () => {
  const h = fixture(), tree = h.render(), css = readFileSync(cssUrl, 'utf8')
  for (const slot of ['SOURCE_SELECTION_SLOT', 'VERIFIED_MEDIA_SLOT', 'DETAILS_SLOT', 'GLOBAL_STATUS_SLOT']) assert.match(text(tree), new RegExp(slot))
  for (const slot of ['RECORDINGS_VIEW', 'RESULTS_VIEW', 'REPORTS_VIEW']) assert.doesNotMatch(text(tree), new RegExp(slot))
  assert.equal(nodes(tree, (node) => node.type === 'main').length, 1)
  assert.equal(nodes(tree, (node) => node.type === 'fieldset' && nodes(node, (child) => child.type === 'legend' && text(child) === 'New study decision').length > 0).length, 1)
  assert.match(text(tree), /Slide 7 class examples/)
  assert.match(text(tree), /Vans, minibuses and small delivery vehicles/)
  assert.match(css, /\.review-studio__media\s+:is\(video,\s*img\)\s*\{[^}]*object-fit:\s*contain/s)
  assert.doesNotMatch(css, /object-fit:\s*cover/)
  assert.match(css, /\.review-studio[^{}]*:focus-visible/)
  assert.match(css, /@media\s*\(max-width:\s*640px\)/)
  assert.match(css, /prefers-reduced-motion/)
  assert.deepEqual(violations, [])
})

test('four sidebar views mount only the selected body with global status and navigation-only callbacks', () => {
  const h = fixture()
  for (const [view, label] of [['recordings', 'Recordings'], ['review', 'Review'], ['results', 'Results'], ['reports', 'Reports']]) {
    h.props.activeView = view
    const tree = h.render(), content = text(tree)
    assert.equal(nodes(tree, (node) => node.type === 'main').length, 1)
    const bodies = nodes(tree, (node) => node.props['data-studio-view'] !== undefined)
    assert.equal(bodies.length, 1); assert.equal(bodies[0].props['data-studio-view'], view)
    assert.equal(content.split('GLOBAL_STATUS_SLOT').length - 1, 1)
    assert.equal(button(tree, label).props['aria-current'], 'page')
    for (const [name, marker] of [['recordings', 'RECORDINGS_VIEW'], ['review', 'VERIFIED_MEDIA_SLOT'], ['results', 'RESULTS_VIEW'], ['reports', 'REPORTS_VIEW']]) {
      if (name === view) assert.match(content, new RegExp(marker))
      else assert.doesNotMatch(content, new RegExp(marker))
    }
    assert.equal(nodes(tree, (node) => node.type === 'button' && text(node) === 'Details').length, view === 'review' ? 1 : 0)
    button(tree, label).props.onClick()
    assert.equal(h.calls.at(-1).name, 'navigate'); assert.equal(h.calls.at(-1).args[0], view)
    assert.equal(nodes(tree, (node) => typeof node.props.className === 'string' && /(^|\s)(shell|panel|page-header|button-row|notice)(\s|$)/.test(node.props.className)).length, 0)
  }
  assert.ok(h.calls.every((call) => call.name === 'navigate'))
  assert.deepEqual(violations, [])
})

test('the full-dashboard operations view preserves the selected Studio body while hiding it', () => {
  const h = fixture()
  h.props.activeView = 'recordings'
  h.props.operations = { active: false, open: () => { h.props.operations.active = true },
    content: jsx('div', { children: 'OPERATIONS_CONTROLS' }) }

  let tree = h.render()
  assert.equal(button(tree, 'Recordings').props['aria-current'], 'page')
  assert.equal(nodes(tree, (node) => node.props.hidden === true && text(node) === 'OPERATIONS_CONTROLS').length, 1)
  button(tree, 'Live operations').props.onClick()

  tree = h.render()
  assert.equal(button(tree, 'Live operations').props['aria-current'], 'page')
  assert.equal(button(tree, 'Recordings').props['aria-current'], undefined)
  assert.equal(nodes(tree, (node) => node.props.hidden === true && text(node).includes('RECORDINGS_VIEW')).length, 1)
  assert.equal(nodes(tree, (node) => node.type === 'main').length, 1)
})

test('full-dashboard review keeps attribution explicit without exposing technical fields', () => {
  const h = fixture()
  h.props.operations = { active: false, open: () => {}, content: null }
  Object.assign(h.props.review.draft, {
    decision_made: true, entry_origin: 'automated_walkthrough', actor: 'Previous automation', reason: 'Visible vehicle type',
  })

  let tree = h.render()
  assert.match(text(tree), /Vehicle classification/)
  assert.doesNotMatch(text(tree), /Entry origin|Scoped saved summary|Line crossings|Previous automation/)
  button(tree, 'Save & next').props.onClick()
  assert.equal(h.calls.some(({name}) => name === 'save'), false)

  tree = h.render()
  assert.match(text(tree), /Enter the reviewer’s name/)
  const actor = nodes(tree, (node) => node.type === 'label' && text(node).startsWith('Reviewer name'))[0]
  const input = nodes(actor, (node) => node.type === 'input')[0]
  assert.equal(input.props.value, '')
  input.props.onChange({ target: { value: 'Study reviewer' } })
  assert.ok(h.calls.some(({name,args}) => name === 'draft' && args[0].actor === 'Study reviewer' && args[0].entry_origin === 'operator_entry'))
})
