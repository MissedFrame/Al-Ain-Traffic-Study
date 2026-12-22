import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import { renderToStaticMarkup } from 'react-dom/server'
import { jsx } from 'react/jsx-runtime'

const require = createRequire(import.meta.url)
const ts = require('typescript')
const code = ts.transpileModule(readFileSync(new URL('../src/ProfileComparison.tsx', import.meta.url), 'utf8'), {
  fileName: 'ProfileComparison.tsx',
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
}).outputText
const components = {}
Function('require', 'exports', code)(name => name.endsWith('.css') ? {} : require(name), components)

const leg = { processed: 100, replaced: 0, fps: 25, p95_decision_ms: 50, wall_seconds: 9, scored: 30,
  source_frames: 100, max_gap_ms: 40, coverage_gaps: 0, classes: { LV: 7, UNKNOWN: 3 } }
const clip = { label: 'Demo', production: leg, candidate: leg, full_alternative: { LV: 9, UNKNOWN: 1 },
  paired: 10, paired_changes: { gained: 2 }, review_suggestions: { LV: 1 }, roi: { passes: 20 },
  training: { status: 'blocked', reason: 'calibrated_run_required', views: 30 } }
const render = overrides => renderToStaticMarkup(jsx(components.ComparisonResults, { clip: { ...clip, ...overrides } }))

test('Archived live alternatives are separate from production votes and review suggestions', () => {
  const page = render({})
  assert.match(page, /Archived comparison/)
  assert.match(page, /Comparison<\/th><td>10<\/td><td>9</)
  assert.match(page, /Production voting on experimental tracks<\/th><td>10<\/td><td>7</)
  assert.match(page, /2 gained a class/)
  assert.match(page, /1 review suggestion\./)
  assert.match(page, /No calibrated local model configured/)
  assert.doesNotMatch(page, /role="alert"/)
})

test('Missing class evidence and lost coverage are explicit even when there are zero unknowns', () => {
  const page = render({ production: { ...leg, classes: {}, coverage_gaps: 12, max_gap_ms: 1400, scored: 0 } })
  assert.match(page, /Live classifications cannot be compared/)
  assert.match(page, /Production had 12 gaps/)
  assert.match(page, /1400 ms/)
})

test('Saved tracks, shared scoring cost and structurally short tracks stay separate', () => {
  const page = render({ recording: { tracks: 24, eligible_tracks: 19, baseline: { HV: 16, UNKNOWN: 8 },
    alternative: { HV: 18, UNKNOWN: 6 }, query_only: { HV: 17, UNKNOWN: 7 }, seconds: 12.5, suggestions: { HV: 2 }, withdrawals: 0, switched: 0 } })
  assert.match(page, /Saved recording · 24 fixed tracks/)
  assert.match(page, /5 tracks lack enough/)
  assert.match(page, /12.5 s for shared inference/)
  assert.match(page, /Revised matching only<\/th><td>24<\/td><td>0<\/td><td>0<\/td><td>17</)
  assert.match(render({ recording: { error: 'Receipt mismatch' } }), /Receipt mismatch/)
})

test('Optional matching replay has its own classes, timings, changes and warnings', () => {
  const page = render({ matching: { ...leg, classes: { LV: 8, UNKNOWN: 2 }, scored: 0, coverage_gaps: 2,
    max_gap_ms: 980, wall_seconds: 10.5, paired: 9, paired_changes: { lost: 3 }, review_suggestions: { LV: 4 } } })
  assert.doesNotMatch(render({}), /Revised matching only/)
  assert.match(page, /Production<\/th>.*Revised matching only<\/th><td>10<\/td><td>8<.*Comparison<\/th>/)
  assert.match(page, /Revised matching only processed 100 of 100 frames in 10.5 s/)
  assert.match(page, /Revised matching only had 2 gaps/)
  assert.match(page, /Revised matching only scored 0 frames/)
  assert.match(page, /9 matched crossings.*3 lost a class.*4 review suggestions/)
})

const production = { ...leg, policy_id: 'uvh26_live_query_aware_v3', classes: { LV: 8, UNKNOWN: 2 } }
const previous = { ...leg, policy_id: 'uvh26_live_query_aware_v2', paired: 8, paired_changes: { gained: 3 },
  review_suggestions: {}, wall_seconds: 12.2 }

test('Revised matching is production and the experimental run has distinct voting counts and score timing', () => {
  const page = render({ production })
  assert.match(page, /Production · revised matching<\/th><td>10<\/td><td>8</)
  assert.match(page, /Experimental<\/th><td>10<\/td><td>9</)
  assert.match(page, /Production voting on experimental tracks<\/th><td>10<\/td><td>7</)
  assert.match(page, /Production → Experimental · 10 matched crossings · 2 gained a class/)
  assert.match(page, /Score P95 measures the delay from frame admission to UVH-26 scoring/)
  assert.doesNotMatch(page, /Archived comparison|Previous production|Revised matching only|tracker only/)
})

test('Previous production is optional and changes run from previous to current production', () => {
  const page = render({ production, previous: { ...previous, coverage_gaps: 1, max_gap_ms: 850, scored: 0 } })
  assert.match(page, /Previous production<\/th><td>10<\/td><td>7</)
  assert.match(page, /Previous production → Production · 8 matched crossings · 3 gained a class/)
  assert.match(page, /Previous production processed 100 of 100 frames in 12.2 s/)
  assert.match(page, /Previous production had 1 gap /)
  assert.match(page, /Previous production scored 0 frames/)
})

test('New saved runs compare previous, revised production and experimental votes on the same tracks', () => {
  const page = render({ production, recording: { tracks: 24, eligible_tracks: 19,
    previous: { LV: 16, UNKNOWN: 8 }, baseline: { LV: 17, UNKNOWN: 7 }, alternative: { LV: 18, UNKNOWN: 6 },
    seconds: 11, suggestions: { LV: 1 }, withdrawals: 0, switched: 0 } })
  assert.match(page, /Previous production<\/th><td>24<\/td><td>16</)
  assert.match(page, /Production · revised matching<\/th><td>24<\/td><td>17</)
  assert.match(page, /Experimental<\/th><td>24<\/td><td>18</)
  assert.doesNotMatch(page, /Revised matching only/)
})

test('Previous production replay is opt-in', () => {
  const html = renderToStaticMarkup(jsx(components.ProfileComparison, { disabled: false }))
  assert.match(html, /Include previous production/)
  assert.match(html, /Production uses revised UVH-26 matching/)
  assert.doesNotMatch(html, /checked=""/)
  assert.match(html, /at least 9 minutes/)
})

test('Evidence review separates original votes from suggestions and links', () => {
  const page = render({ production, evidence_review: { methods: { fragment_link: 1 },
    selection: { queue_frames: 2, deferred: 4, replacements: [{ original: 8, selected: 9 }] },
    frame_comparison: { shared_frames: 220, shared_samples: 83 },
    postprocess_seconds: 0.12, opinions: [{ seconds: 111.4441, track_id: 'a:3', production: 'UNKNOWN',
    alternative: 'HV', method: 'fragment_link', successor: 'a:7', supporting_views: 3, support_span_us: 600000 }] },
    recording: { evidence_review: true, tracks: 10, eligible_tracks: 9, baseline: leg.classes,
      alternative: leg.classes, seconds: 2, suggestions: {}, withdrawals: 0, switched: 0,
      timing_groups: { eligible: 9, too_few_observations: 1 }, eligible_unknowns: { baseline: 2, alternative: 1 },
      standalone: { UNKNOWN: 3 }, standalone_withdrawals: 1, standalone_switched: 0, guarded: 2,
      guards: { unsupported_gain: 1, withdrawal: 1 },
      candidate_recovery_tracks: 2, candidate_recovery_frames: 4, recovery_frames: 6 } })
  assert.match(page, /9 eligible · 1 with fewer than three observations · 0 shorter than 500 ms/)
  assert.match(page, /2 in production · 1 proposed/)
  assert.match(page, /220 processed frames and 83 UVH-26 samples/)
  assert.match(page, /Samples held for one more view 4 · Later frames selected 1/)
  assert.match(page, /Unknown 3 · Withdrawals 1 · Switches 0/)
  assert.match(page, /Changes blocked 2 · Unsupported gains 1/)
  assert.match(page, /Evidence review · proposed/)
  assert.match(page, /Same replay before review/)
  assert.match(page, /111.44 s/)
  assert.match(page, /Continuation #7/)
  assert.match(page, /Recovery targeted 2 unresolved tracks on 4 frames/)
  assert.doesNotMatch(page, /extra motorcycle detections|Production voting on experimental/)
})

async function openPanel(sources, job = { state: 'idle' }) {
  let index, effect
  const slots = [], posts = [], panel = {}
  const hooks = {
    useState(initial) {
      const key = index++
      if (!(key in slots)) slots[key] = initial
      return [slots[key], next => { slots[key] = typeof next === 'function' ? next(slots[key]) : next }]
    },
    useEffect(callback) { effect = callback },
  }
  const fetch = async (path, options) => {
    if (options.method === 'POST') posts.push([path, JSON.parse(options.body)])
    return { ok: true, json: async () => path.endsWith('/sources') ? [...sources] : job }
  }
  Function('require', 'exports', 'fetch', 'window', code)(name =>
    name === 'react' ? hooks : name.endsWith('.css') ? {} : require(name), panel, fetch, { setTimeout: () => 0 })
  function draw() {
    index = 0
    return panel.ProfileComparison({ disabled: false })
  }
  function all(node, type) {
    if (node?.type === type) return [node.props]
    const children = node?.props?.children
    return children ? [children].flat().flatMap(child => all(child, type)) : []
  }
  draw().props.onToggle({ currentTarget: { open: true } })
  draw()
  const cleanup = effect()
  await new Promise(resolve => setImmediate(resolve))
  return { draw, posts, cleanup, find: (node, type) => all(node, type)[0], all }
}

test('Starting a comparison only sends optional evidence review when selected', async () => {
  for (const includePrevious of [false, true]) for (const evidence of [false, true]) {
    const { draw, posts, cleanup, find } = await openPanel([{ id: '90', label: '90 s' }])
    if (includePrevious) find(draw(), 'input').onChange({ target: { checked: true } })
    const profile = find(draw(), 'select')
    assert.equal(profile.value, 'experimental')
    if (evidence) profile.onChange({ target: { value: 'evidence' } })
    const start = find(draw(), 'button')
    assert.equal(start.disabled, false)
    start.onClick()
    await new Promise(resolve => setImmediate(resolve))
    cleanup()
    assert.deepEqual(posts, [['/api/profile-comparison', { source: '90', include_previous: includePrevious, ...(evidence ? { evidence_review: true } : {}) }]])
  }
})

const demos = ['90', '180'].map(id => ({ id, label: id + ' s', coverage_eligible: true }))

test('Coverage runs both eligible demos without obsolete profile flags', async () => {
  const { draw, posts, cleanup, find, all } = await openPanel([...demos, { id: 'old', label: 'Archived' }])
  find(draw(), 'input').onChange({ target: { checked: true } })
  find(draw(), 'select').onChange({ target: { value: 'evidence' } })
  find(draw(), 'select').onChange({ target: { value: 'coverage' } })
  const html = renderToStaticMarkup(draw())
  assert.match(html, /Coverage &amp; speed · recordings/)
  assert.match(html, /Use previous serial baseline/)
  assert.equal(find(draw(), 'input').checked, false)
  assert.doesNotMatch(html, /Include previous production|10 Hz|9 minutes|Archived/)
  assert.equal(all(draw(), 'select')[1].value, 'both')
  find(draw(), 'button').onClick()
  await new Promise(resolve => setImmediate(resolve))
  cleanup()
  assert.deepEqual(posts, [['/api/profile-comparison', { source: 'both', include_previous: false, coverage_review: true }]])
})

test('Serial reference is opt-in, exclusive to coverage and independent from the live previous production flag', async () => {
  for (const profile of ['coverage', 'experimental', 'evidence']) {
    const { draw, posts, cleanup, find } = await openPanel(demos)
    assert.doesNotMatch(renderToStaticMarkup(draw()), /Use previous serial baseline/)
    find(draw(), 'select').onChange({ target: { value: 'coverage' } })
    find(draw(), 'input').onChange({ target: { checked: true } })
    assert.match(renderToStaticMarkup(draw()), /replaces the production pass.*Coverage review stays parallel/)
    find(draw(), 'select').onChange({ target: { value: profile } })
    if (profile !== 'coverage') {
      assert.doesNotMatch(renderToStaticMarkup(draw()), /Use previous serial baseline/)
      assert.equal(find(draw(), 'input').checked, false)
    }
    find(draw(), 'button').onClick()
    await new Promise(resolve => setImmediate(resolve))
    cleanup()
    const flags = profile === 'coverage' ? { coverage_review: true, serial_reference: true }
      : profile === 'evidence' ? { evidence_review: true } : {}
    assert.deepEqual(posts, [['/api/profile-comparison', { source: 'both', include_previous: false, ...flags }]])
  }
})

test('Coverage blocks incompatible selections until the owner chooses an eligible source', async () => {
  const { draw, posts, cleanup, find, all } = await openPanel([demos[0], { ...demos[1], coverage_eligible: false },
    { id: 'saved', label: 'Saved run', coverage_eligible: true }])
  find(draw(), 'select').onChange({ target: { value: 'coverage' } })
  const html = renderToStaticMarkup(draw())
  assert.doesNotMatch(html, /Both demos|180 s/)
  assert.match(html, /Choose an eligible recording/)
  assert.equal(find(draw(), 'button').disabled, true)
  all(draw(), 'select')[1].onChange({ target: { value: 'saved' } })
  assert.equal(find(draw(), 'button').disabled, false)
  find(draw(), 'button').onClick()
  await new Promise(resolve => setImmediate(resolve))
  cleanup()
  assert.deepEqual(posts, [['/api/profile-comparison', { source: 'saved', include_previous: false, coverage_review: true }]])
})

test('Reopened coverage jobs keep the running source and expose progress and cancellation', async () => {
  const { draw, posts, cleanup, find, all } = await openPanel(demos, {
    state: 'running', id: 'run-1', source: '180', coverage_review: true, stage: 'Tracking',
    detail: '120 frames', progress: 5,
  })
  const controls = all(draw(), 'select')
  assert.deepEqual(controls.map(c => [c.value, c.disabled]), [['coverage', true], ['180', true]])
  assert.match(renderToStaticMarkup(draw()), /Tracking.*120 frames.*value="5"/)
  const stop = find(draw(), 'button')
  assert.equal(stop.children, 'Stop comparison')
  stop.onClick()
  await new Promise(resolve => setImmediate(resolve))
  cleanup()
  assert.deepEqual(posts, [['/api/profile-comparison/run-1/stop', {}]])
})

test('Reopened coverage jobs lock the baseline to the running profile and show its processing mode', async () => {
  for (const [version, serial] of [['v2', false], ['v2', true], ['v1', true]]) {
    const { draw, cleanup, find } = await openPanel(demos, {
      state: 'running', source: 'both', coverage_review: true, profile_id: 'recording_coverage_' + version,
      ...(version === 'v2' ? { serial_reference: serial } : {}),
    })
    const control = find(draw(), 'input')
    assert.equal(control.checked, serial)
    assert.equal(control.disabled, true)
    assert.match(renderToStaticMarkup(draw()), serial ? /Previous serial baseline vs coverage review · parallel/ : /Production · parallel vs coverage review · parallel/)
    cleanup()
  }
})

const recording = {
  frames: 200, tracks: 10, total_tracks: 11, replaced: 0, lookahead: true, tracking_fps: 20, tracking_seconds: 10,
  scoring_seconds: 4, wall_seconds: 16, fps: 12.5, counts: { LV: 6, HV: 1, UNKNOWN: 3 },
  proposed_counts: { LV: 6, HV: 1, UNKNOWN: 3 }, suggestions: [], first_frames: 80, recovery_frames: 10,
  timing_limited: 1, temporal_candidates: 0, fragment_candidates: 0,
}
const coverage = {
  production: recording, matching_frames: 200, changed_labels: 0, changed_reasons: 0, withdrawals: 0, switches: 0,
  candidate: { ...recording, tracking_fps: 25, tracking_seconds: 8, wall_seconds: 14, fps: 200 / 14,
    recovery_frames: 9, temporal_candidates: 4, fragment_candidates: 2, proposed_counts: { LV: 7, HV: 1, UNKNOWN: 2 },
    suggestions: [{ source_track_id: 4, study_class: 'LV', method: 'supplemental_views', supporting_views: 3, support_span_us: 680000 }] },
}
const renderCoverage = overrides => renderToStaticMarkup(jsx(components.ComparisonResults, {
  clip: { label: 'Demo', coverage_review: { ...coverage, ...overrides } },
}))

test('Coverage separates complete recording timings, tracking parity, automatic counts and review proposals', () => {
  const html = renderCoverage({})
  assert.match(html, /12.50 → 14.29.*\+14.3% vs production/)
  assert.match(html, /Production · parallel.*Coverage review · parallel/)
  assert.match(html, /Both passes use parallel preprocessing/)
  assert.match(html, /200 \/ 200.*10 motor tracks of 11 total/)
  assert.match(html, /Tracking FPS.*20.00.*25.00/)
  assert.match(html, /Coverage · automatic<\/th><td>10<\/td><td>6<.*30.00%/)
  assert.match(html, /If all proposals are approved<\/th><td>10<\/td><td>7<.*20.00%/)
  assert.match(html, /Tracks with recurring class evidence · 4.*Possible fragments · 2/)
  assert.match(html, /#4<\/th><td>LV<\/td><td>Additional observations<\/td><td>3<\/td><td>680 ms/)
  assert.doesNotMatch(html, /role="alert"|live crossings|Archived comparison|shared inference/)
})

test('Serial runs, including archived v1 comparisons, identify the actual baseline and combined FPS scope', () => {
  const html = renderCoverage({ production: { ...recording, lookahead: false } })
  assert.match(html, /\+14.3% vs serial baseline/)
  assert.match(html, /Previous serial baseline.*Coverage review · parallel/)
  assert.match(html, /Motor tracks by class.*Previous serial baseline/)
  assert.match(html, /adds both parallel preprocessing and UVH-26 review/)
  assert.match(html, /Combined FPS divides source frames by elapsed time/)
  assert.doesNotMatch(html, /vs production|Production · parallel|Both passes use parallel/)
})

test('Coverage flags tracking differences and class changes and handles empty recordings', () => {
  const changed = renderCoverage({ matching_frames: 199, withdrawals: 1 })
  assert.match(changed, /role="alert">Tracking differed/)
  assert.match(changed, /role="alert">Automatic decisions.*Withdrawals 1/)
  const empty = { ...recording, counts: {}, proposed_counts: {}, tracks: 0, total_tracks: 0, fps: 0, timing_limited: 0 }
  assert.doesNotMatch(renderCoverage({ production: empty, candidate: empty }), /NaN|Infinity|Suggestions for human review/)
})

test('Coverage shows temporal and fragment diagnostics apart from class proposals', () => {
  const html = renderCoverage({ candidate: { ...coverage.candidate, timing_groups: { too_short: 2 },
    tentative_timing_candidates: 1, temporal_preview: [{ track: 9, leader: 'MV', views: 3 }],
    fragment_preview: [{ track: 5, successor: 6, gap_ms: 120 }] } })
  assert.match(html, /Under 500 ms · 2/)
  assert.match(html, /#9 · MV in 3 independent views/)
  assert.match(html, /#5 → #6 · 120 ms gap/)
  assert.match(html, /do not count as additional classifications/)
})
