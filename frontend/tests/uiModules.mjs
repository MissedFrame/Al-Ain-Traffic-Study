// Actual src/ui presentation modules for the inert JSX harnesses. The shared UI
// components (icons, status chips, copy buttons, health chip) are compiled from
// source with inert hooks: they render their real markup, but never poll the API,
// touch the clipboard or schedule timers. HealthChip's API boundary throws if called.
import { readFileSync } from 'node:fs'
import { createRequire } from 'node:module'
import vm from 'node:vm'

const ts = createRequire(import.meta.url)('typescript')
const names = ['icons', 'StatusChip', 'CopyButton', 'HealthChip']
const inertHooks = Object.freeze({
  useState: (value) => [typeof value === 'function' ? value() : value, () => {}],
  useRef: (value) => ({ current: value }),
  useEffect() {},
  useId: () => 'inert-ui-id',
})
const forbiddenApi = { getSystemStatus() { throw new Error('Forbidden UI boundary: HealthChip status poll') } }

/** Module map entries ('./ui/<name>') for a harness, built with that harness's JSX runtime. */
export function uiModules(jsxRuntime) {
  const cache = new Map()
  function load(name) {
    if (cache.has(name)) return cache.get(name)
    assert(names.includes(name), `Unexpected UI module ${name}`)
    const url = new URL(`../src/ui/${name}.tsx`, import.meta.url)
    const result = ts.transpileModule(readFileSync(url, 'utf8'), { fileName: `${name}.tsx`, reportDiagnostics: true,
      compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } })
    assert(!result.diagnostics?.some((d) => d.category === ts.DiagnosticCategory.Error), `UI module ${name} has diagnostics`)
    const module = { exports: {} }
    cache.set(name, module.exports)
    vm.runInNewContext(result.outputText, {
      module, exports: module.exports,
      require(dependency) {
        if (dependency === 'react') return inertHooks
        if (dependency === 'react/jsx-runtime') return jsxRuntime
        if (dependency === '../api') return forbiddenApi
        if (dependency.startsWith('./')) return load(dependency.slice(2))
        throw new Error(`Unexpected UI runtime import ${dependency}`)
      },
    }, { filename: url.pathname })
    return module.exports
  }
  return Object.fromEntries(names.map((name) => [`./ui/${name}`, load(name)]))
}

function assert(condition, message) { if (!condition) throw new Error(message) }
