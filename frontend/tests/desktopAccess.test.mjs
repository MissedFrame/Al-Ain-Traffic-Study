import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { renderToStaticMarkup } from 'react-dom/server'
import * as jsxRuntime from 'react/jsx-runtime'
import ts from 'typescript'

const js = ts.transpileModule(readFileSync(new URL('../src/DesktopAccess.tsx', import.meta.url), 'utf8'), {
  fileName: 'DesktopAccess.tsx',
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
}).outputText

async function display(role, permissions, fail = false) {
  const state = [], tasks = [], requests = []
  let index = 0
  const hooks = {
    useState(initial) {
      const key = index++
      if (key >= state.length) state[key] = initial
      return [state[key], value => { state[key] = value }]
    },
    useEffect(run) { tasks.push(run) },
  }
  const me = { sid: 'S-1-5-21-101', name: 'North <Team>', role, permissions }
  const payloads = {
    me, 'access/users': { items: [{ ...me, updated: '2026-12-20T10:00:00Z' }] },
    'access/audit': { items: [{ ...me, id: 1, utc: '2026-12-20T10:00:00Z', project: 'site-99',
      action: 'review.save', outcome: 'success', operation: 'abcdef123456789', subject: 'cam01' }] },
  }
  const fetch = async (url, options) => {
    assert.equal(options.mode, 'same-origin')
    assert.equal(options.cache, 'no-store')
    assert.equal(options.redirect, 'error')
    const key = url.replace('/api/desktop/', '')
    requests.push(key)
    return { ok: !fail, json: async () => payloads[key] }
  }
  const exports = {}
  Function('exports', 'require', 'fetch', js)(exports, m => m === 'react' ? hooks : jsxRuntime, fetch)
  exports.default()
  tasks[0]()
  await new Promise(resolve => setImmediate(resolve))
  index = 0
  return [renderToStaticMarkup(exports.default()), requests]
}

test('Unassigned identity can request access without seeing the roster', async () => {
  const [html, requests] = await display('unassigned', [])
  assert.deepEqual(requests, ['me'])
  assert.match(html, /Awaiting access/)
  assert.match(html, /S-1-5-21-101/)
  assert.doesNotMatch(html, /Audit history|Add account/)
})

test('Lead audit access is independent of account management', async () => {
  const [html, requests] = await display('lead', ['view', 'audit'])
  assert.deepEqual(requests, ['me', 'access/audit'])
  assert.match(html, /Audit history/)
  assert.match(html, /Review decision/)
  assert.doesNotMatch(html, /Edit role|Add account/)
})

test('Administrators see role controls and properly escaped account names', async () => {
  const [html, requests] = await display('admin', ['view', 'manage', 'audit'])
  assert.deepEqual(requests, ['me', 'access/users', 'access/audit'])
  assert.match(html, /North &lt;Team&gt;/)
  assert.match(html, /Edit role/)
  assert.match(html, /Add account/)
  assert.match(html, /My account details/)
  assert.doesNotMatch(html, /Newest|Older entries|A start alone|AL AIN TRAFFIC STUDY/)
})

test('Identity failure never leaves role controls visible', async () => {
  const [html, requests] = await display('admin', ['view', 'manage', 'audit'], true)
  assert.deepEqual(requests, ['me'])
  assert.match(html, /Unable to load account details/)
  assert.doesNotMatch(html, /Audit history|Edit role|Add account/)
})
