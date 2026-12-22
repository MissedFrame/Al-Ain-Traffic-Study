import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import ts from 'typescript'

const code = ts.transpileModule(readFileSync(new URL('../src/desktopNavigation.ts', import.meta.url), 'utf8'), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
}).outputText
const navigation = {}
Function('exports', code)(navigation)
const { isDesktopPane, paneUrl, paneFromUrl } = navigation
const origin = 'http://127.0.0.1:43123'

test('The five desktop toolbar destinations round-trip through local links and history URLs', () => {
  for (const pane of ['wall', 'field', 'review', 'projects', 'access']) {
    assert.equal(isDesktopPane(pane), true)
    const link = paneUrl(pane)
    assert.equal(link, '/?workspace=' + pane)
    assert.equal(paneFromUrl(link, origin), pane)
    assert.equal(paneFromUrl(origin + link, origin), pane)
    assert.equal(paneFromUrl(link + '#details', origin), pane)
  }
})

test('The user can keep a hidden draft when a project or recording switch would discard it', () => {
  const code = ts.transpileModule(readFileSync(new URL('../src/workspaceSwitch.ts', import.meta.url), 'utf8'), {
    compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
  }).outputText
  let draft
  const messages = [], api = {}
  const document = { querySelector(selector) {
    if (selector === '[data-workspace-draft]') return draft
    if (selector === 'meta[name="al-ain-return-home"][content="1"]') return {}
    return null
  } }
  const window = { confirm(message) { messages.push(message); return false } }
  Function('exports', 'document', 'window', code)(api, document, window)
  assert.equal(api.canReturnHome(), true)
  assert.equal(api.confirmWorkspaceSwitch(), true)
  assert.equal(messages.length, 0)
  draft = { hidden: true, dataset: { workspaceDraft: 'Projects' }, value: 'private input' }
  assert.equal(api.confirmWorkspaceSwitch(), false)
  assert.equal(messages.length, 1)
  assert.match(messages[0], /Projects/)
  assert.doesNotMatch(messages[0], /private input/)
})

test('Only known workspace names from the native host can select a pane', () => {
  for (const value of [undefined, null, false, 1, {}, ['wall'], 'constructor', '__proto__',
                       'Wall', 'wall ', '/?workspace=wall', 'projects&workspace=review']) {
    assert.equal(isDesktopPane(value), false)
  }
})

test('Private workspace navigation rejects other sessions, credentials and ambiguous URLs', () => {
  for (const href of [
    'http://127.0.0.1:43124/?workspace=wall',
    'http://localhost:43123/?workspace=wall',
    'https://127.0.0.1:43123/?workspace=wall',
    'http://admin@127.0.0.1:43123/?workspace=wall',
    '//example.test/?workspace=access',
    'javascript:alert(1)', 'about:blank', 'http://[broken',
    '/assets/?workspace=wall', '/api/field?workspace=field', '/recording-review?workspace=review',
    '/', '/?workspace=', '/?workspace=archive', '/?workspace=wall&workspace=field',
    '/?workspace=access&next=/api/field', '/?extra=1&workspace=review',
  ]) assert.equal(paneFromUrl(href, origin), null, href)
})
