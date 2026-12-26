import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import { renderToStaticMarkup } from 'react-dom/server'
import * as jsxRuntime from 'react/jsx-runtime'
import ts from 'typescript'

const js = ts.transpileModule(readFileSync(new URL('../src/DesktopProjects.tsx', import.meta.url), 'utf8'), {
  fileName: 'DesktopProjects.tsx',
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
}).outputText

const wall = {}
Function('exports', ts.transpileModule(readFileSync(new URL('../src/fieldWallState.ts', import.meta.url), 'utf8'), {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
}).outputText)(wall)
const readiness = {}
Function('exports', 'require', ts.transpileModule(readFileSync(new URL('../src/SurveyReadiness.tsx', import.meta.url), 'utf8'), {
  fileName: 'SurveyReadiness.tsx',
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX },
}).outputText)(readiness, () => jsxRuntime)

async function mount(permissions, {
  online = false, denied = false, survey = {}, canReturn = false, active = true, library,
  confirm = () => true, template,
} = {}) {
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
  const project = {
    project_id: 'HSR-01', name: 'Survey <One>', atc_start: '2026-12-21', tmc_tuesday: '2026-12-22',
    cameras: 1, links: 1, turning: 1, weaving: 0, raw_gb: 40, budget_gib: 55, problems: [],
  }
  const payloads = {
    '/api/desktop/me': denied ? { detail: 'Permission denied' } : { permissions },
    '/api/desktop/projects': library ?? { can_open: true, entries: [{ ...project, current: true }], current: project },
    '/api/field': { configured: active, online },
    '/api/field/hsr': {
      configured: active, scheduler_enabled: online, mapping_verified: true,
      sites: [
        { id: 'F02-ATC-1', kind: 'ATC', name: 'Tube link', expected: 672, complete: 672, partial: 0, missing: 0 },
        { id: 'F01-TMC-1', kind: 'TMC', name: 'Turning', camera_id: 'cam01', expected: 72, complete: 11, partial: 1, missing: 60 },
      ],
      ...survey,
    },
  }
  const fetch = async (url, options) => {
    requests.push([url, options])
    if (url.endsWith('/template')) return { ok: true, json: async () => template }
    if (url.endsWith('/validate')) return { ok: true, json: async () => project }
    return { ok: !(denied && url === '/api/desktop/me'), json: async () => payloads[url] }
  }
  const exports = {}
  const libs = { react: hooks, 'react/jsx-runtime': jsxRuntime, './ui/icons': { Icon: () => null }, './DesktopProjects.css': {}, './SurveyReadiness': readiness,
    './fieldWallState': wall, './workspaceSwitch': { canReturnHome: () => canReturn, confirmWorkspaceSwitch: confirm } }
  Function('exports', 'require', 'fetch', 'document', js)(exports, m => libs[m], fetch, { querySelector: () => null })
  exports.default()
  tasks[0]()
  await new Promise(resolve => setImmediate(resolve))
  index = 0
  assert.deepEqual(requests.map(([url]) => url).sort(), Object.keys(payloads).sort())
  for (const [, options] of requests)
    assert.deepEqual(options, { mode: 'same-origin', cache: 'no-store', redirect: 'error' })
  function render() {
    index = 0
    const tree = exports.default()
    // Render the setup component with the same hook state on each interaction.
    const setup = find(tree, node => node.props.initial === template && !!template)
    return setup ? setup.type(setup.props) : tree
  }
  function find(node, match) {
    if (Array.isArray(node)) return node.map(child => find(child, match)).find(Boolean)
    if (node?.props) return match(node) ? node : find(node.props.children, match)
  }
  function control(type, match) {
    const node = find(render(), node => node.type === type && match(node.props))
    assert.ok(node, 'Missing ' + type + ' ' + match)
    return node.props
  }
  const button = label => control('button', p => p['aria-label'] === label || [p.children].flat().includes(label))
  return { requests, html: () => renderToStaticMarkup(render()), button, control }
}

async function display(permissions, options) {
  return (await mount(permissions, options)).html()
}

test('Reviewers see project status and coverage without creation or start controls', async () => {
  const html = await display(['view', 'review'])
  assert.match(html, /Survey &lt;One&gt;/)
  assert.match(html, /683 complete of 744 · 1 partial · 60 missing/)
  assert.match(html, /Current project/)
  assert.match(html, /Tube CSV/)
  assert.match(html, /cam01/)
  assert.equal(html.match(/Survey &lt;One&gt;/g).length, 1)
  assert.doesNotMatch(html, /New HSR project|Start field recorder|Open project|Find project|Al Ain Traffic Study/)
})

test('Projects avoids duplicating native navigation and offers a way back only after switching context', async () => {
  const home = await display(['view'])
  assert.doesNotMatch(home, /target="_blank"|Open in new window|Return to workspace|href="\/\?workspace=/)
  const selected = await display(['view'], { canReturn: true })
  assert.match(selected, /Return to workspace/)
})

test('Recorder start requires operational permission and offline status', async () => {
  const html = await display(['view', 'operate'])
  assert.match(html, /Start field recorder/)
  assert.doesNotMatch(html, /New HSR project|Confirm start/)
  const online = await display(['view', 'operate', 'setup'], { online: true })
  assert.match(online, /New HSR project/)
  assert.match(online, /Recorder online/)
  assert.match(online, /Armed/)
  assert.doesNotMatch(online, /Start field recorder|Stop idle recorder/)
  const idle = await display(['view', 'operate'], { online: true, survey: { scheduler_enabled: false } })
  assert.match(idle, /Stop idle recorder/)
  assert.doesNotMatch(idle, /Confirm stop|Start field recorder/)
})

test('Canceling a recorder confirmation sends no command', async () => {
  for (const online of [true, false]) {
    const view = await mount(['view', 'operate'], { online, survey: { scheduler_enabled: false } })
    view.button(online ? 'Stop idle recorder' : 'Start field recorder').onClick()
    assert.match(view.html(), online ? /Confirm stop/ : /Confirm start/)
    view.button('Cancel').onClick()
    assert.doesNotMatch(view.html(), /Confirm start|Confirm stop/)
    assert.equal(view.requests.length, 4)
  }
})

test('A denied identity leaves library data and project actions hidden', async () => {
  const html = await display([], { denied: true })
  assert.match(html, /Permission denied/)
  assert.doesNotMatch(html, /New HSR project|Start field recorder|HSR-01|Survey coverage/)
})

test('An offline empty plan can export a draft without claiming verification or arming readiness', async () => {
  const html = await display(['view', 'setup'], { survey: {
    schedule_ready: true, can_export: true, mapping_reference_entered: true, mapping_observations_checked: false,
    submission: { status: 'draft', certified: false, blockers: { coverage: 'Missing quarters', authority: 'External review' } },
    sites: [{ id: 'link', name: 'Links', kind: 'ATC', expected: 15360, missing: 15360, partial: 0, complete: 0 }],
  } })
  assert.match(html, /Recorder offline/)
  assert.match(html, /Disarmed/)
  assert.match(html, /0 complete of 15,360 · 0 partial · 15,360 missing/)
  assert.doesNotMatch(html, /Site type|incomplete site and link quarters/)
  assert.match(html, /Draft delivery · 2 checks outstanding/)
  assert.match(html, /Reference entered.*Check observed codes.*Draft export available/)
  assert.doesNotMatch(html, /Ready to arm|Verified/)
})

test('Empty library has a single starting point with role-appropriate guidance', async () => {
  const empty = { active: false, library: { can_open: true, entries: [] } }
  const lead = await display(['view', 'setup'], empty)
  assert.match(lead, /No saved projects/)
  assert.equal(lead.match(/<button/g).length, 1)
  assert.match(lead, /New HSR project/)
  assert.doesNotMatch(lead, /Recorder offline|Find project|No active survey|Open project/)
  const viewer = await display(['view'], empty)
  assert.match(viewer, /Ask a survey lead/)
  assert.doesNotMatch(viewer, /New HSR project|Start field recorder/)
})

test('Saved projects are searchable and opening a project requires the workspace switch check', async () => {
  const entries = ['RoadA', 'RoadB'].map(project_id => ({ project_id, name: project_id, cameras: 8, links: 2 }))
  let approved = false
  const view = await mount(['view'], { active: false, library: { can_open: true, entries }, confirm: () => approved })
  view.control('input', p => p.type === 'search').onChange({ target: { value: 'roadb' } })
  assert.doesNotMatch(view.html(), /RoadA/)
  await view.button('Open project RoadB').onClick()
  assert.equal(view.requests.length, 4)
  approved = true
  await view.button('Open project RoadB').onClick()
  assert.equal(view.requests.at(-1)[0], '/api/desktop/projects/RoadB/open')
  assert.equal(view.requests.at(-1)[1].method, 'POST')
  const locked = await display(['view'], { active: false, library: { can_open: false, entries, skipped: 1 } })
  assert.match(locked, /switching is unavailable/)
  assert.match(locked, /Unavailable projects · 1/)
  assert.doesNotMatch(locked, /Open project/)
})

test('Optional settings survive step changes, and creating a project still requires validation and confirmation', async () => {
  const template = {
    plan: { project_id: 'HSR-01', name: 'Survey', sites: [{ id: 'site', kind: 'TMC' }],
      holidays: [], adr_weekend: [], mapping: { video_classes: {}, tube_classes: {} } },
    settings: { reserve_gib: 60, cameras: [{ site: 'site', camera_id: 'cam01', main: 'example' }] },
  }
  const view = await mount(['view', 'setup'], { template })
  await view.button('New HSR project').onClick()
  assert.match(view.html(), /<details class="dp-option"><summary>Recording limits/)
  assert.doesNotMatch(view.html(), />Back<|data-workspace-draft|Discard draft/)
  view.control('input', p => p.value === 60).onChange({ target: { value: '80' } })
  assert.match(view.html(), /data-workspace-draft="Projects"/)
  await view.button('Validate and create').onClick()
  assert.match(view.html(), /New projects start disarmed/)
  assert.doesNotMatch(view.html(), />Create project</)
  await view.button('Validate settings').onClick()
  const [url, options] = view.requests.at(-1)
  assert.equal(url, '/api/desktop/projects/validate')
  assert.equal(JSON.parse(options.body).settings.reserve_gib, 80)
  assert.ok(view.button('Create project').disabled)
  view.control('input', p => p.type === 'checkbox').onChange({ target: { checked: true } })
  assert.equal(view.button('Create project').disabled, false)
  await view.button('Survey plan').onClick()
  assert.match(view.html(), /80 GiB reserve/)
  await view.button('Validate and create').onClick()
  assert.doesNotMatch(view.html(), />Create project</)
})

test('Project setup renders the supplied ITC scheme and preserves legacy mappings without adding 3W by default', async () => {
  for (const video_classes of [{MC:'MC',CAR:'CAR',VAN:'VAN',UNKNOWN:'UNKNOWN'}, {LV:'LV',MV:'MV',HV:'HV',MC:'MC',UNKNOWN:'UNKNOWN'}]) {
    const template = {
      plan: { project_id: 'HSR-01', name: 'Survey', sites: [{ id: 'site', kind: 'TMC' }],
        holidays: [], adr_weekend: [], mapping: { video_classes, tube_classes: {} } },
      settings: { reserve_gib: 60, cameras: [{ site: 'site', camera_id: 'cam22', main: 'example' }] },
    }
    const view = await mount(['view','setup'], {template})
    await view.button('New HSR project').onClick()
    const html = view.html()
    if ('LV' in video_classes) {
      assert.match(html,/3W \(three-wheeler\)/)
      assert.doesNotMatch(html,/Video · VAN/)
    } else {
      assert.match(html,/Video · VAN/)
      assert.doesNotMatch(html,/Video · LV|Video · 3W/)
    }
    await view.button('Validate and create').onClick()
    await view.button('Validate settings').onClick()
    assert.deepEqual(JSON.parse(view.requests.at(-1)[1].body).plan.mapping.video_classes,video_classes)
  }
})

async function pointSetup() {
  const sites=['F02-ATC-1','F01-TMC-1','F02-TMC-1','F02-TMC-2','F04-TMC-1','F06-TMC-1','F09-TMC-1','F09-TMC-2']
    .map(id=>({id,name:id,kind:id.includes('ATC')?'ATC':id.startsWith('F09')?'OD':'TMC',latitude:24.5,longitude:54.5}))
  const template={
    plan:{project_id:'HSR-01',name:'Survey',sites,holidays:[],adr_weekend:[],mapping:{video_classes:{},tube_classes:{}}},
    settings:{reserve_gib:60,cameras:sites.slice(1).map(({id},i)=>({site:id,camera_id:'cam0'+(i+1),
      movement:{gates:[{name:'A'},{name:'B'}]}}))},
  }
  const view=await mount(['view','setup'],{template})
  await view.button('New HSR project').onClick()
  const control=(type,label)=>view.control(type,p=>p['aria-label']===label)
  const select=(label,value)=>control('select',label).onChange({target:{value}})
  return {view,sites,control,site:id=>select('Survey location',id),point:ref=>select('TTM point',ref),
    enter:(label,value)=>control('input',label).onChange({target:{value}}),
    validate:async()=>{
      await view.button('Validate and create').onClick()
      await view.button('Validate settings').onClick()
    }}
}

test('The HSR location editor leaves the original sites intact and limits TTM choices to each figure',async()=>{
  const {view,site,sites,control,validate}=await pointSetup()
  assert.doesNotMatch(view.html(),/TTM point/)
  for(const [id,refs] of [['F01-TMC-1',[1,2]],['F02-TMC-1',[3,4]],['F04-TMC-1',[5]],['F06-TMC-1',[6]],['F09-TMC-1',[7,8]]]){
    site(id)
    const selector=control('select','TTM point')
    assert.equal(selector.value,'')
    assert.deepEqual(selector.children.flat().map(c=>c.props.value),['',...refs.map(n=>'TMC-'+n)])
    if(id.startsWith('F02'))assert.match(view.html(),/Jubail figure labels are ambiguous/)
    if(id.startsWith('F09'))assert.match(view.html(),/figure and register order differ/)
  }
  assert.doesNotMatch(view.html(),/data-workspace-draft/)
  await validate()
  assert.deepEqual(JSON.parse(view.requests.at(-1)[1].body).plan.sites,sites)
})

test('TTM register claims need a surveyor reference and CRS, preserve coordinates and never inherit another location’s evidence',async()=>{
  const {view,site,point,enter,control,validate,sites}=await pointSetup()
  site('F09-TMC-1'); point('TMC-8')
  assert.match(view.html(),/data-workspace-draft="Projects"/)
  enter('Confirmed CRS','Survey grid A')
  enter('Surveyor confirmation reference','TBD')
  const before=view.requests.length
  await validate()
  assert.equal(view.requests.length,before)
  assert.match(view.html(),/surveyor confirmation for F09-TMC-1/)
  await view.button('Survey plan').onClick()
  enter('Surveyor confirmation reference','Survey log 5')
  enter('Road arm for A','Northbound')
  site('F09-TMC-2')
  assert.equal(control('select','TTM point').value,'')
  assert.ok(control('select','TTM point').children.flat().find(c=>c.props.value==='TMC-8').props.disabled)
  await validate()
  const saved=JSON.parse(view.requests.at(-1)[1].body).plan.sites
  assert.deepEqual(saved,sites.map(s=>s.id!=='F09-TMC-1'?s:{...s,tmc_point:{
    reference:'TMC-8',crs:'Survey grid A',confirmation:'Survey log 5',gate_arms:{A:'Northbound'},
  }}))
  await view.button('Survey plan').onClick()
  site('F09-TMC-1'); point('TMC-7')
  assert.equal(control('input','Surveyor confirmation reference').value,'')
  assert.equal(control('input','Confirmed CRS').value,'')
  point('')
  await validate()
  assert.equal(JSON.parse(view.requests.at(-1)[1].body).plan.sites.find(s=>s.id==='F09-TMC-1').tmc_point,null)
})
