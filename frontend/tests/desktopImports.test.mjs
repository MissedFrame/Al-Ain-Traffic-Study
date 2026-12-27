import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { renderToStaticMarkup } from 'react-dom/server'
import * as jsxRuntime from 'react/jsx-runtime'
import ts from 'typescript'

const js = ts.transpileModule(readFileSync(new URL('../src/DesktopImports.tsx', import.meta.url), 'utf8'), {
  fileName: 'DesktopImports.tsx',
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
}).outputText

async function display(permissions, { current = true, empty = false, simulation = false, pending = 0, failed = 0, frames = 0, online = false, canReturn = false, confirm = () => true, automatic = false } = {}) {
  const state = [], effects = [], requests = [], timers = []
  let index = 0, finished = 0
  const hooks = {
    useState(initial) {
      const key = index++
      if (key >= state.length) state[key] = initial
      return [state[key], value => { state[key] = value }]
    },
    useEffect(run) { effects.push(run) },
    useRef(initial) {
      const [ref] = hooks.useState({ current: initial })
      return ref
    },
  }
  const recording = {
    id: 'd6515975-6f21-4da4-a127-e693a0c68586', current, name: 'Site & survey.mp4',
    width: 640, height: 360, fps: 25, frames: 2251, seconds: 90.04, created_utc: '2026-12-20T12:00:00Z',
    sha256: 'a'.repeat(64),
    analysis_mode: automatic ? 'dense' : undefined,
  }
  const api = '/api/desktop/imports'
  const data = {
    [api]: { entries: [recording], can_open: true, skipped: 0 },
    '/api/field': { online, cameras: [{ analysis: { enabled: online, failed, pending, frames,
      automatic_review: automatic ? {before: 32, after: 45, unknown: 1, primary_seconds: 6.2, review_seconds: 14.4} : undefined,
    } }] },
  }
  const fetch = async (url, options) => {
    requests.push([url, options])
    return { ok: true, json: async () => data[url] }
  }
  const exports = {}
  const libs = { react: hooks, 'react/jsx-runtime': jsxRuntime, './DesktopImports.css': {},
    './workspaceSwitch': { canReturnHome: () => canReturn, confirmWorkspaceSwitch: confirm } }
  Function('exports', 'require', 'fetch', 'setTimeout', js)(exports, k => libs[k], fetch, fn => timers.push(fn))
  function render() {
    index = effects.length = 0
    return exports.default({ permissions, empty, simulation, onComplete: () => { ++finished } })
  }
  render()
  for (const effect of effects) effect()
  await new Promise(resolve => setImmediate(resolve))
  render()
  for (const effect of effects.slice(1)) effect()
  await new Promise(resolve => setImmediate(resolve))
  if (current && !simulation) await timers[0]()
  assert.deepEqual(requests.map(([url]) => url), current && !simulation ? [api, '/api/field', '/api/field'] : [api])
  for (const [, options] of requests)
    assert.deepEqual(options, { mode: 'same-origin', cache: 'no-store', redirect: 'error' })
  const tree = render()
  function button(label, node = tree) {
    if (Array.isArray(node)) return node.map(child => button(label, child)).find(Boolean)
    if (!node?.props) return
    if (node.type === 'button' && node.props.children === label) return node.props
    return button(label, node.props.children)
  }
  return { html: renderToStaticMarkup(tree), finished, button, requests, recording }
}

test('An empty workspace shows the picker and saved videos directly without idle controls', async () => {
  const { html, requests } = await display(['view', 'operate'], { current: false, empty: true })
  assert.match(html, /type="file"/)
  assert.match(html, /Open recording/)
  assert.doesNotMatch(html, /<dialog|id="import-library"|Reset line|Analyze video|Close|Refresh/)
  assert.equal(requests.length, 1)
  const viewer = await display(['view'], { current: false, empty: true })
  assert.match(viewer.html, /Open recording/)
  assert.doesNotMatch(viewer.html, /<dialog|type="file"/)
})

test('A simulation keeps its own controls separate from an imported recording', async () => {
  const { html, requests } = await display(['view', 'operate'], { simulation: true, online: true, frames: 2251 })
  assert.match(html, /Video library/)
  assert.doesNotMatch(html, /Stop idle worker|Analyze video|Complete ·|Offline recording/)
  assert.equal(requests.length, 1)
})

test('A viewer can browse standalone videos without file upload or worker controls', async () => {
  const { html } = await display(['view'], { current: false })
  assert.match(html, /Video library/)
  assert.match(html, /Open recording/)
  assert.match(html, /Site &amp; survey\.mp4/)
  assert.doesNotMatch(html, /type="file"|Import video|Analyze video|Stop idle worker/)
})

test('A viewer can return from a standalone recording without receiving operating controls', async () => {
  const { html } = await display(['view'], { canReturn: true })
  assert.match(html, /Return to workspace/)
  assert.doesNotMatch(html, /Analyze video|Stop idle worker|target="_blank"|separate Review Studio window/)
  assert.doesNotMatch((await display(['view'])).html, /Return to workspace/)
})

test('Canceling a data switch sends no request, and accepting only opens the selected workspace', async () => {
  for (const label of ['Open recording', 'Return to workspace']) {
    let approved = false
    const view = await display(['view'], { current: false, canReturn: true, confirm: () => approved })
    const action = view.button(label)
    assert.ok(action && !action.disabled)
    await action.onClick()
    assert.equal(view.requests.length, 1, 'Only the library read is allowed after cancellation')
    approved = true
    await action.onClick()
    assert.equal(view.requests.length, 2)
    const [url, options] = view.requests[1]
    assert.equal(url, label === 'Open recording' ? '/api/desktop/imports/' + view.recording.id + '/open' :
      '/api/desktop/workspace/home')
    assert.deepEqual(options, { method: 'POST', mode: 'same-origin', cache: 'no-store', redirect: 'error',
      headers: { 'Content-Type': 'application/json' }, body: '{}' })
  }
})

test('Import selection reads local metadata and waits for an explicit analysis request', async () => {
  const { html, finished } = await display(['view', 'operate'])
  assert.match(html, /type="file"/)
  assert.match(html, /Analyze video/)
  assert.match(html, /640 × 360/)
  assert.equal(finished, 0)
})

test('Pending or failed analysis remains incomplete and shows the appropriate action', async () => {
  const active = await display(['view', 'operate'], { online: true, pending: 1, frames: 100 })
  assert.match(active.html, /Analyzing/)
  assert.doesNotMatch(active.html, /Analyze video|Stop idle worker/)
  assert.equal(active.finished, 0)
  const failed = await display(['view', 'operate'], { online: true, failed: 1, frames: 100 })
  assert.match(failed.html, /Retry analysis/)
  assert.equal(failed.finished, 0)
})

test('Repeated completion polls open review only once', async () => {
  const { html, finished } = await display(['view', 'operate'], { online: true, frames: 2251 })
  assert.match(html, /Complete · 2251 frames/)
  assert.match(html, /Stop idle worker/)
  assert.doesNotMatch(html, /Analyze video|Retry analysis/)
  assert.equal(finished, 1)
})

test('Completed automatic recording displays the profile, crossings and separate stage times', async () => {
  const { html } = await display(['view'], { frames: 2251, automatic: true })
  assert.match(html, /Automatic · Dense traffic/)
  assert.match(html, /Crossings 32 → 45 · 1 unidentified · First pass 6.2 s · Review 14.4 s/)
  assert.doesNotMatch(html, /Analyze video/)
})
