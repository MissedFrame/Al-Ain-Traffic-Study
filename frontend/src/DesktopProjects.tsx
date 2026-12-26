import { useEffect, useState } from 'react'
import { Icon } from './ui/icons'
import { fieldCameraIds } from './fieldWallState'
import { canReturnHome, confirmWorkspaceSwitch } from './workspaceSwitch'
import { DraftChecks, StorageEstimate, type StoragePlan, type Submission } from './SurveyReadiness'
import './DesktopProjects.css'

const root = '/api/desktop/projects'
const field = '/api/field'
const kinds = { ATC: 'Tube counts', TMC: 'Turning', OD: 'Weaving' }
const split = (s: string) => s.split(',').map(v => v.trim()).filter(Boolean)
const fmt = (n: number) => n.toLocaleString('en-US')
type TtmPoint = { reference:string; crs:string; confirmation:string; gate_arms?:Record<string,string> }
type Site = {
  id: string; name: string; kind: keyof typeof kinds; directions: string[]; camera_id: string | null
  latitude?: number | null; longitude?: number | null; field_notes?: string | null
  tmc_point?: TtmPoint | null
}
// Scope figures use local numbers. The TTM register numbers all eight locations together.
const ttmFigures: Record<string,string[]> = {
  F01:['TMC-1','TMC-2'], F02:['TMC-3','TMC-4'], F04:['TMC-5'], F06:['TMC-6'], F09:['TMC-7','TMC-8'],
}
function ttmOptions(site?: Site) {
  return site && site.kind!=='ATC' && /^F\d{2}-TMC-\d+$/.test(site.id) ? ttmFigures[site.id.slice(0,3)] ?? [] : []
}
type Location = Site & { expected: number; complete: number; partial: number; missing: number; issues: string[] }
type Survey = {
  configured: boolean; sites?: Location[]; message?: string; can_export?: boolean; mapping_verified?: boolean
  scheduler_enabled?: boolean; schedule_ready?: boolean; service_online?: boolean; submission?: Submission; storage?: StoragePlan
  mapping_reference_entered?: boolean; mapping_observations_checked?: boolean
}
type Camera = {
  scene_profile?: 'coverage' | 'dense' | 'dense_recovery' | 'hsr_precision' | 'parallel_precision' | 'dense_precision' | 'overhead' | 'overhead_precision' | 'overhead_consensus' | null
  name: string; camera_id: string; site: string; main: string; sub: string | null; max_mbps: number; line: number[]
  calibration_id: string | null; sync_checked_at: string | null; clock_offset_ms: number | null; sync_uncertainty_ms: number | null
  movement: {
    kind: string; gates: {name: string; line: number[]; role?: string; enter_direction: string}[]
    routes: {origin: string; destination: string; turn: string}[]
    max_travel_seconds?: number
  }
}
type Plan = {
  project_id: string; name: string; atc_start: string; tmc_tuesday: string; holidays: string[]
  adr_weekend: string[]; weekend_reference: string | null; calendar_confirmed: boolean
  sync_valid_hours: number; sites: Site[]
  mapping: { tube_classes: Record<string, string>; video_classes: Record<string, string>; approval_reference: string | null }
}
type Settings = { relay_port: number; segment_seconds: number; reserve_gib: number; shift_hours: number; defer_analysis_during_capture?: boolean; cameras: Camera[] }
type Draft = { plan: Plan; settings: Settings }
type Summary = {
  project_id: string; name: string; atc_start: string; tmc_tuesday: string; full_scope: boolean
  links: number; turning: number; weaving: number; cameras: number; current?: boolean
  raw_gb: number; budget_gib: number; pilot: boolean; problems: string[]; storage?: StoragePlan
}
type Library = { entries: Summary[]; current?: Summary; skipped: number; can_open: boolean }
type Details = { library: Library; survey: Survey; cameras: { configured: boolean; online: boolean }; permissions: string[] }

async function request<T>(path: string, body?: unknown): Promise<T> {
  const r = await fetch(path, {
    mode: 'same-origin', cache: 'no-store', redirect: 'error',
    ...(body !== undefined ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}),
  })
  const answer = await r.json()
  if (!r.ok) throw new Error(typeof answer?.detail === 'string' ? answer.detail : 'Unable to complete the project action.')
  return answer
}

async function read(): Promise<Details> {
  const [identity, library, cameras, survey] = await Promise.all([
    request<{ permissions: string[] }>('/api/desktop/me'), request<Library>(root),
    request<Details['cameras']>(field), request<Survey>(field + '/hsr'),
  ])
  return { library, cameras, survey, permissions: identity.permissions }
}

function Coverage({ sites }: { sites: Location[] }) {
  const [filter, setFilter] = useState('All')
  const options = Object.entries(kinds).filter(([key]) => sites.some(s => s.kind === key))
  const active = options.some(([key]) => filter === key) ? filter : 'All'
  const selected = sites.filter(s => active === 'All' || s.kind === active)
  const sum = (key: 'expected' | 'complete' | 'partial' | 'missing') => selected.reduce((n, s) => n + s[key], 0)
  return <section className="dp-card">
    <div className="dp-row"><h2>Survey coverage</h2>
      {options.length > 1 && <select aria-label="Site type" value={active} onChange={e => setFilter(e.target.value)}>
        <option value="All">All locations</option>
        {options.map(([k, v]) => <option key={k} value={k}>{v}</option>)}
      </select>}
    </div>
    <p>15-minute intervals · {fmt(sum('complete'))} complete of {fmt(sum('expected'))} · {fmt(sum('partial'))} partial · {fmt(sum('missing'))} missing</p>
    <div className="dp-table"><table>
      <thead><tr><th>Site</th><th>Source</th><th>Complete</th><th>Partial</th><th>Missing</th></tr></thead>
      <tbody>{selected.map(s => <tr key={s.id}>
        <th>{s.name}<small>{s.id}</small>{s.issues?.map(issue => <small className="dp-warn" key={issue}>{issue}</small>)}</th>
        <td>{s.camera_id ?? 'Tube CSV'}</td><td><progress max={s.expected || 1} value={s.complete} /> {s.complete} / {s.expected}</td>
        <td>{s.partial}</td><td>{s.missing}</td>
      </tr>)}</tbody>
    </table></div>
  </section>
}

function SummaryCard({ value }: { value: Summary }) {
  return <>
    <div className="dp-totals">{([
      ['Tube links', value.links], ['Turning sites', value.turning], ['Weaving sites', value.weaving],
      ['Main footage', fmt(value.raw_gb) + ' GB'], ['Recording with reserve', fmt(value.budget_gib) + ' GiB'],
    ] as const).map(([k, v]) => <div key={k}><small>{k}</small><strong>{v}</strong></div>)}</div>
    <p>Tube start {value.atc_start} · Video start {value.tmc_tuesday} · Dubai time</p>
    <StorageEstimate plan={value.storage}/>
    {!!value.problems.length && <details className="dp-checks"><summary>Project checks · {value.problems.length} outstanding</summary>
      <ul>{value.problems.map(issue => <li key={issue}>{issue}</li>)}</ul>
    </details>}
  </>
}

const coordinates = ['X1', 'Y1', 'X2', 'Y2']
function Line({ name, points, update }: { name: string; points: number[]; update(value: number[]): void }) {
  return <div className="dp-line">{coordinates.map((coord, i) =>
    <label key={coord}>{coord}<input type="number" aria-label={name + ' ' + coord} min="0" max="1" step="0.01" value={points[i] ?? ''}
      onChange={e => update(points.map((p, j) => i === j ? e.target.valueAsNumber : p))}/></label>)}</div>
}

function GatePlan({ camera, change }: { camera: Camera; change(patch: Partial<Camera>): void }) {
  const { movement: m } = camera
  const [still, setStill] = useState<File>()
  const [image, setImage] = useState('')
  const [drawing, draw] = useState<number | null>(null)
  const [start, setStart] = useState<number[]>()
  const [badImage, setBadImage] = useState(false)
  useEffect(() => {
    if (!still) { setImage(''); return }
    const url = URL.createObjectURL(still)
    setImage(url)
    return () => URL.revokeObjectURL(url)
  }, [still])
  const move = (patch: Partial<Camera['movement']>) => change({ movement: { ...m, ...patch } })
  const gate = (i: number, data: Partial<typeof m.gates[number]>) => {
    const old = m.gates[i]!.name
    const routes = data.name == null ? m.routes : m.routes.map(r => ({ ...r,
      origin: r.origin === old ? data.name! : r.origin, destination: r.destination === old ? data.name! : r.destination,
    }))
    move({ gates: m.gates.map((g, j) => j === i ? { ...g, ...data } : g), routes })
  }
  const trace = (i: number) => { setStart(undefined); draw(drawing === i ? null : i) }
  const layers = [{ name: 'Count', line: camera.line }, ...m.gates]
  return <>
    <h3>Movement geometry</h3>
    <p>Reference image · PNG or JPEG, up to 20 MiB. The image stays on this computer.</p>
    <input aria-label="Local camera still" type="file" accept="image/jpeg,image/png"
      data-workspace-draft={still ? 'Projects (gate layout)' : undefined} onChange={e => {
        const file = e.target.files?.[0]
        if (file && (file.size > 20 * 1024 * 1024 || !['image/jpeg', 'image/png'].includes(file.type))) {
          setBadImage(true); setStill(undefined); return
        }
        setBadImage(false); setStill(file)
      }}/>
    {badImage && <p className="dp-warn">Choose a readable PNG or JPEG up to 20 MiB.</p>}
    <div className={'dp-sketch' + (drawing == null ? '' : ' drawing')}>
      {image && <img src={image} alt="Local camera reference" draggable={false} onError={() => { setStill(undefined); setBadImage(true) }}/>}
      <svg viewBox="0 0 1000 560" preserveAspectRatio="none" role="img" aria-label="Gate layout" onClick={e => {
        if (drawing == null) return
        const bounds = e.currentTarget.getBoundingClientRect()
        const point = [(e.clientX - bounds.left) / bounds.width, (e.clientY - bounds.top) / bounds.height].map(v => Math.round(v * 1000) / 1000)
        if (!start) { setStart(point); return }
        const line = [...start, ...point]
        if (drawing === -1) change({ line })
        else gate(drawing, { line })
        trace(drawing)
      }}>
        {layers.map((g, n) => {
          const [x1 = 0, y1 = 0, x2 = 1, y2 = 1] = g.line
          const color = n === 0 ? '#ffe78f' : '#63ffe0'
          return <g key={n}><line x1={x1*1000} y1={y1*560} x2={x2*1000} y2={y2*560} stroke={color} strokeWidth="4"/>
            <circle cx={x1*1000} cy={y1*560} r="7" fill={color}/>
            <text x={Math.min(865, x1*1000+10)} y={Math.max(25, y1*560-8)} fill={color}>{g.name}</text></g>
        })}
        {start && <circle cx={start[0]!*1000} cy={start[1]!*560} r="8" fill="white"/>}
      </svg>
    </div>
    {drawing != null && <p className="dp-good">Place the {start ? 'end' : 'start'} point for {layers[drawing + 1]?.name}.</p>}
    <div className="dp-row"><h3>Counting line</h3><button onClick={() => trace(-1)}>{drawing === -1 ? 'Cancel drawing' : 'Draw line'}</button></div>
    {m.gates.map((g, i) => <div key={i} className="dp-gate">
      <div className="dp-row">
        <label>Gate name<input value={g.name} onChange={e => gate(i, { name: e.target.value })}/></label>
        <label>Role<select value={g.role ?? 'both'} onChange={e => gate(i, { role: e.target.value })}>
          <option value="both">Both</option><option value="entry">Entry</option><option value="exit">Exit</option>
        </select></label>
        <label>Entry direction<select value={g.enter_direction} onChange={e => gate(i, { enter_direction: e.target.value })}>
          <option value="negative_to_positive">− to +</option><option value="positive_to_negative">+ to −</option>
        </select></label>
        <button aria-label={(drawing === i ? 'Cancel drawing ' : 'Draw gate ') + g.name}
          onClick={() => trace(i)}>{drawing === i ? 'Cancel drawing' : 'Draw gate'}</button>
        {m.gates.length > 2 && <button aria-label={'Remove gate ' + g.name} onClick={() => {
          draw(null); setStart(undefined)
          move({ gates: m.gates.filter((_, j) => j !== i), routes: m.routes.filter(r => r.origin !== g.name && r.destination !== g.name) })
        }}>Remove</button>}
      </div>
    </div>)}
    <button className="dp-add" disabled={m.gates.length >= 12} onClick={() => {
      const name = [...'ABCDEFGHIJKL'].find(v => !m.gates.some(g => g.name === v))!
      move({ gates: [...m.gates, { name, line: [.1, .1, .9, .1], enter_direction: 'negative_to_positive' }] })
    }}>Add gate</button>
    <details className="dp-option">
      <summary>Line and gate coordinates · 0 to 1</summary>
      <div className="dp-stack">
        <div><strong>Counting line</strong><Line name="Count" points={camera.line} update={line => change({ line })}/></div>
        {m.gates.map((g, i) => <div key={i}><strong>Gate {g.name}</strong>
          <Line name={'Gate ' + g.name} points={g.line} update={line => gate(i, { line })}/></div>)}
      </div>
    </details>
    <h3>Routes</h3>
    <label>Maximum travel time (seconds)<input type="number" min="0.1" max="600" step="0.1" value={m.max_travel_seconds ?? 120}
      onChange={e => move({ max_travel_seconds: +e.target.value })}/></label>
    {m.routes.map((r,i) => <div className="dp-row dp-route" key={i}>
      {(['origin','destination'] as const).map(k => <label key={k}>{k === 'origin' ? 'From' : 'To'}
        <select value={r[k]} onChange={e => move({ routes: m.routes.map((v,j) => i === j ? {...v, [k]: e.target.value} : v) })}>
          {m.gates.map((g,n) => <option key={n}>{g.name}</option>)}</select>
      </label>)}
      <label>Movement<input value={r.turn} onChange={e => move({ routes: m.routes.map((v,j) => i === j ? {...v, turn:e.target.value} : v) })}/></label>
      <button aria-label={'Remove route ' + (i + 1)} onClick={() => move({ routes: m.routes.filter((_,j) => j !== i) })}>Remove</button>
    </div>)}
    {m.kind === 'weaving' && !m.routes.length && <p>Includes all distinct allowed origin and destination pairs.</p>}
    <button className="dp-add" disabled={m.routes.length >= 128} onClick={() => move({
      routes: [...m.routes, { origin: m.gates[0]!.name, destination: m.gates[1]!.name, turn: 'Through' }],
    })}>Add route</button>
  </>
}

const setupSteps = ['Survey plan', 'Tube links', 'Video sites', 'Validate and create']

function Setup({ initial, dismiss, created }: { initial: Draft; dismiss(): void; created(s: Summary): void }) {
  const [draft, set] = useState(initial)
  const { plan, settings } = draft
  const [included, include] = useState(new Set(plan.sites.map(s => s.id)))
  const [step, next] = useState(0)
  const [position, choose] = useState(0)
  const [pending, wait] = useState(false)
  const [result, show] = useState<Summary>()
  const [message, say] = useState('')
  const [confirmed, confirm] = useState(false)
  const [directions, setDirections] = useState<Record<string,string>>({})
  const labels = Object.keys(plan.mapping.video_classes)
  // Older broad-group plans may omit three-wheelers. Preserve their approved mapping unless edited.
  if (labels.includes('LV') && !labels.includes('3W')) labels.push('3W')
  const [codes, setCodes] = useState(Object.entries(initial.plan.mapping.tube_classes).map(([from, to]) => ({ from, to })))
  const [holidays, setHolidays] = useState(initial.plan.holidays.join(', '))
  const [weekends, setWeekends] = useState(initial.plan.adr_weekend.join(', '))
  const [siteId, selectSite] = useState(plan.sites[0]?.id ?? '')
  const [positions, setPositions] = useState<Record<string, {lat: string; lon: string; notes: string}>>({})
  const site = plan.sites.find(s => s.id === siteId)
  const options = ttmOptions(site)
  const point = site?.tmc_point
  const gatesAt = (id:string) => settings.cameras.find(c => c.site===id)?.movement?.gates.map(g => g.name) ?? []
  const gateNames = gatesAt(siteId)
  const armNames = [...new Set([...gateNames,...Object.keys(point?.gate_arms ?? {})])].filter(Boolean)
  const coords = positions[siteId] ?? {lat: String(site?.latitude ?? ''), lon: String(site?.longitude ?? ''), notes: site?.field_notes ?? ''}
  function withLocation(s: Site) {
    const ttm = s.tmc_point
    if (ttm && ttmOptions(s).length) {
      const evidence = (v:string) => v.trim().length>=2 && !/^(N\/A|TBD|UNKNOWN|PENDING|NONE)$/i.test(v.trim())
      if (!ttmOptions(s).includes(ttm.reference) || !evidence(ttm.crs) || !evidence(ttm.confirmation))
        throw new Error('Check the TTM point, coordinate system and surveyor confirmation for '+s.id+' in Survey plan.')
      if (Object.entries(ttm.gate_arms ?? {}).some(([name,arm])=>!gatesAt(s.id).includes(name) || !arm.trim()))
        throw new Error('Check the gate names and road arms for '+s.id+' in Survey plan. Clear any obsolete entries.')
    }
    const entry = positions[s.id]
    if (!entry) return s
    const lat = entry.lat.trim(), lon = entry.lon.trim()
    const valid = (value: string, limit: number) => /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)$/.test(value) && Math.abs(Number(value)) <= limit
    if ((lat || lon) && !(valid(lat, 90) && valid(lon, 180)))
      throw new Error('Check both coordinates for ' + s.id + ' in Survey plan.')
    return { ...s, latitude: lat ? Number(lat) : null, longitude: lon ? Number(lon) : null, field_notes: entry.notes.trim() || null }
  }
  const camera = settings.cameras[position]!
  const selected = settings.cameras.filter(c => included.has(c.site))
  const update = (patch: Partial<Plan>) => set({ ...draft, plan: { ...plan, ...patch } })
  const setPoint = (value:TtmPoint|null) => update({sites:plan.sites.map(s=>s.id===siteId ? {...s,tmc_point:value} : s)})
  const configure = (patch: Partial<Settings>) => set({ ...draft, settings: { ...settings, ...patch } })
  const change = (patch: Partial<Camera>) => configure({ cameras: settings.cameras.map((c, i) => i === position ? { ...c, ...patch } : c) })
  const chooseStep = (i: number) => {
    next(i); say(''); show(undefined); confirm(false)
    document.querySelector('.dp-setup')?.scrollIntoView({ block:'start' })
  }
  const toggle = (id: string) => {
    const updated = new Set(included)
    if (updated.has(id)) updated.delete(id); else updated.add(id)
    include(updated)
  }
  const assign = (id: string) => {
    // IDs follow their endpoints. Swap site assignments without duplicating a camera ID.
    const swap = (v: string | null) => v === id ? camera.camera_id : v === camera.camera_id ? id : v
    set({
      plan: { ...plan, sites: plan.sites.map(s => ({...s, camera_id: swap(s.camera_id)})) },
      settings: { ...settings, cameras: settings.cameras.map(c => ({ ...c, camera_id: swap(c.camera_id)! })) },
    })
  }
  async function submit(create: boolean) {
    if (pending) return
    wait(true); say('')
    try {
      if (!selected.length) throw new Error('Choose at least one video site.')
      if (codes.some(p => !p.from.trim() || !p.to.trim()) || new Set(codes.map(c => c.from.trim())).size !== codes.length)
        throw new Error('Check duplicate and empty tube codes in Survey plan.')
      const body = {
        settings: { ...settings, cameras: selected },
        plan: { ...plan, holidays: split(holidays), adr_weekend: split(weekends),
          sites: plan.sites.filter(s => included.has(s.id)).map(withLocation).map(s => directions[s.id] == null ? s : {
            ...s, directions: split(directions[s.id]!),
          }),
          mapping: { ...plan.mapping, tube_classes: Object.fromEntries(codes.map(p => [p.from.trim(),p.to.trim()])) },
        },
      }
      const summary = await request<Summary>(root + (create ? '' : '/validate'), body)
      if (create) created(summary)
      else show(summary)
    } catch (error) {
      say(error instanceof Error ? error.message : 'Check the survey and retry.')
    } finally { wait(false) }
  }
  const dirty = draft !== initial || included.size !== plan.sites.length ||
    holidays !== initial.plan.holidays.join(', ') || weekends !== initial.plan.adr_weekend.join(', ') ||
    codes.length !== Object.keys(initial.plan.mapping.tube_classes).length ||
    codes.some(({from, to}) => initial.plan.mapping.tube_classes[from] !== to) ||
    Object.keys(directions).length > 0 || Object.keys(positions).length > 0
  return <fieldset className="dp-setup" disabled={pending} data-workspace-draft={dirty ? 'Projects' : undefined}>
    <div className="dp-row">
      <h1>New HSR project</h1>
      <button onClick={() => {
        const unsaved = dirty || document.querySelector('.dp-setup [data-workspace-draft]')
        if (!unsaved || window.confirm('Discard this plan and its camera settings?')) dismiss()
      }}>
        {dirty ? 'Discard draft' : 'Cancel'}</button>
    </div>
    <nav className="dp-steps" aria-label="Project setup">{setupSteps.map((v, i) => step === i
      ? <strong key={v} aria-current="step">{i+1} · {v}</strong>
      : <button key={v} onClick={() => chooseStep(i)}>{i+1} · {v}</button>)}</nav>
    {step === 0 && <div className="dp-card">
      <div className="dp-form">
        <label>Project ID<input maxLength={48} value={plan.project_id} onChange={e => update({project_id:e.target.value})}/></label>
        <label>Survey name<input maxLength={100} value={plan.name} onChange={e => update({name:e.target.value})}/></label>
        <label>Tube start · Monday<input type="date" value={plan.atc_start} onChange={e => update({atc_start:e.target.value})}/></label>
        <label>Video start · Tuesday<input type="date" value={plan.tmc_tuesday} onChange={e => update({tmc_tuesday:e.target.value})}/></label>
      </div>
      <p>Dubai time · Tube counts run for seven days. Video runs Tuesday and Wednesday, 06–09, 12–15 and 17–20.</p>
      <label className="dp-check"><input type="checkbox" checked={plan.calendar_confirmed} onChange={e => update({calendar_confirmed:e.target.checked})}/>School term, survey dates and holiday exclusions checked</label>
      <details className="dp-option">
        <summary>Holiday exclusions and ADR weekends</summary>
        <div className="dp-form">
          <label>Holiday exclusions<input placeholder="YYYY-MM-DD, YYYY-MM-DD" value={holidays} onChange={e => setHolidays(e.target.value)}/></label>
          <label>Weekend dates · ADR only<input placeholder="YYYY-MM-DD, YYYY-MM-DD" value={weekends} onChange={e => setWeekends(e.target.value)}/></label>
          <label>Weekend agreement<input value={plan.weekend_reference ?? ''} onChange={e => update({weekend_reference:e.target.value || null})}/></label>
        </div>
      </details>
      <details className="dp-option">
        <summary>Site coordinates and field notes</summary>
        <p>Enter both coordinates in decimal degrees once verified.</p>
        <div className="dp-form">
          <label>Survey location<select aria-label="Survey location" value={siteId} onChange={e => selectSite(e.target.value)}>
            {plan.sites.map(s => <option key={s.id} value={s.id}>{s.id} · {s.name}</option>)}
          </select></label>
          {([['lat','Latitude'],['lon','Longitude'],['notes','Field log or conditions']] as const).map(([k, label]) =>
            <label key={k}>{label}<input value={coords[k]} maxLength={k === 'notes' ? 120 : 20}
              onChange={e => setPositions({...positions, [siteId]: {...coords,[k]:e.target.value}})}/></label>)}
        </div>
        {options.length>0 && <>
          <h3>TTM point confirmation · Optional for drafts</h3>
          <p>Use the surveyor’s register reference and coordinate system (CRS). Keep the projected easting and northing separate from latitude and longitude.</p>
          {siteId.startsWith('F02-') && <p className="dp-warn">Jubail figure labels are ambiguous. Have the surveyor identify both TTM points before confirming.</p>}
          {siteId.startsWith('F09-') && <p className="dp-warn">The E311/E75 figure and register order differ. Have the surveyor confirm both carriageways and weaving directions.</p>}
          <div className="dp-form">
            <label>TTM point<select aria-label="TTM point" value={point?.reference ?? ''}
              onChange={e => setPoint(e.target.value ? {reference:e.target.value,crs:'',confirmation:''} : null)}>
              <option value="">Unconfirmed</option>
              {options.map(reference=><option key={reference} value={reference}
                disabled={plan.sites.some(s=>s.id!==siteId && included.has(s.id) && s.tmc_point?.reference===reference)}>{reference}</option>)}
            </select></label>
            {point && <>
              <label>Confirmed CRS<input aria-label="Confirmed CRS" value={point.crs} maxLength={80}
                onChange={e=>setPoint({...point,crs:e.target.value})}/></label>
              <label>Surveyor confirmation reference<input aria-label="Surveyor confirmation reference" value={point.confirmation} maxLength={120}
                onChange={e=>setPoint({...point,confirmation:e.target.value})}/></label>
            </>}
          </div>
          {point && armNames.length>0 && <>
            <p>Enter agreed road arm names for the video gates. Leave blank to keep the gate name.</p>
            <div className="dp-form">{armNames.map(name=><label key={name}>Road arm · {name}
              {!gateNames.includes(name) && <span className="dp-warn">Gate removed or renamed. Clear this entry.</span>}
              <input aria-label={'Road arm for '+name} value={point.gate_arms?.[name] ?? ''} maxLength={64} placeholder={name}
                onChange={e=>{
                  const arms = {...point.gate_arms}
                  if (e.target.value) arms[name]=e.target.value
                  else delete arms[name]
                  setPoint({...point,gate_arms:arms})
                }}/>
            </label>)}</div>
          </>}
        </>}
      </details>
      <details className="dp-option">
        <summary>Recording limits · {settings.reserve_gib} GiB reserve</summary>
        <label className="dp-check"><input type="checkbox" checked={settings.defer_analysis_during_capture ?? false}
          onChange={e => configure({defer_analysis_during_capture:e.target.checked})}/>
          Defer new analysis jobs until recording ends</label>
        <p>Recording uses the project drive. Allow time for travel, startup and shutdown. Update clock checks in Field controls.</p>
        <div className="dp-form">{([['relay_port','Relay port'],['shift_hours','Shift hours'],['reserve_gib','Reserve (GiB)'],['segment_seconds','Clip seconds']] as const)
          .map(([k,label]) => <label key={k}>{label}<input type="number" value={settings[k]} onChange={e => configure({[k]:+e.target.value})}/></label>)}
          <label>Clock check validity (hours)<input type="number" value={plan.sync_valid_hours} min="1" max="168" onChange={e => update({sync_valid_hours:+e.target.value})}/></label>
        </div>
      </details>
      <details className="dp-option">
        <summary>Reporting codes and approval · {codes.length} tube {codes.length === 1 ? 'code' : 'codes'}</summary>
        <p>Match the tube codes to the counter export. Confirm video and tube groups separately with the ITC liaison.</p>
        <p>Use approved labels only. Keep uncertain weights, axle counts and vehicle types as UNKNOWN until verified.</p>
        <div className="dp-form">{labels.map(k => <label key={k}>Video · {k === '3W' ? '3W (three-wheeler)' : k}<input value={plan.mapping.video_classes[k] ?? ''} placeholder={k === '3W' ? 'No mapping' : undefined} disabled={k === 'UNKNOWN'}
          onChange={e => update({mapping:{ ...plan.mapping, video_classes:{ ...plan.mapping.video_classes, [k]:e.target.value } }})}/></label>)}
          <label>Approval reference<input value={plan.mapping.approval_reference ?? ''} onChange={e => update({mapping:{ ...plan.mapping, approval_reference:e.target.value || null }})}/></label>
        </div>
        {codes.map((p,i) => <div className="dp-row dp-route" key={i}>
          {(['from','to'] as const).map(k => <label key={k}>{k === 'from' ? 'Tube vendor code' : 'Return label'}
            <input value={p[k]} onChange={e => setCodes(codes.map((v,j) => j === i ? {...v,[k]:e.target.value} : v))}/></label>)}
          <button aria-label={'Remove tube code ' + (i + 1)} onClick={() => setCodes(codes.filter((_,j) => i !== j))}>Remove</button>
        </div>)}
        <button disabled={codes.length >= 128} onClick={() => setCodes([...codes,{from:'',to:''}])}>Add tube code</button>
      </details>
    </div>}
    {step === 1 && <div className="dp-card">
      <p>Check each link’s signs. Enter direction codes from the tube CSV, separated by commas.</p>
      <div className="dp-form">{plan.sites.filter(s => s.kind === 'ATC').map(s => <div className="dp-gate" key={s.id}>
        <label className="dp-check"><input type="checkbox" checked={included.has(s.id)} onChange={() => toggle(s.id)}/>{s.id}</label>
        <label>{s.name}<input aria-label={'Directions for ' + s.id} disabled={!included.has(s.id)}
          value={directions[s.id] ?? s.directions.join(', ')} onChange={e => setDirections({...directions,[s.id]:e.target.value})}/></label>
      </div>)}</div>
    </div>}
    {step === 2 && <div className="dp-sides">
      <div className="dp-card">
        <h2>{selected.length} of {settings.cameras.length} sites selected</h2>
        {settings.cameras.map((c,i) => <div key={c.site} className="dp-site">
          <input type="checkbox" aria-label={'Include ' + c.site} checked={included.has(c.site)} onChange={() => toggle(c.site)}/>
          <button aria-pressed={i === position} onClick={() => choose(i)}>
            <strong>{c.site}</strong> · {c.camera_id}<small>{!included.has(c.site) ? 'Excluded' : c.main ? 'Stream entered' : 'Missing main stream'}</small>
          </button>
        </div>)}
      </div>
      <div className="dp-card">
        <h2>{camera.name}</h2>
        <p>{camera.movement.kind === 'turning' ? 'Turning movements' : 'Weaving OD'} · Use private RTSP addresses. Both ends of a route must be visible in this view.</p>
        <fieldset disabled={!included.has(camera.site)}>
          <div className="dp-form">
            <label>Camera ID<select value={camera.camera_id} onChange={e => assign(e.target.value)}>{fieldCameraIds.map(id =>
              <option key={id}>{id}</option>)}</select></label>
            <label>Peak Mbit/s<input type="number" min="0.1" max="100" step=".1" value={camera.max_mbps} onChange={e => change({max_mbps:+e.target.value})}/></label>
            <label>Analysis profile<select value={camera.scene_profile ?? ''} onChange={e => change({scene_profile:(e.target.value || null) as Camera['scene_profile']})}>
              <option value="">Production</option>
              <option value="coverage">Extra UVH views · trial</option>
              <option value="dense">Dense traffic · trial</option>
              <option value="parallel_precision">Parallel inference · trial</option>
              <option value="dense_precision">Dense precision · trial</option>
              <option value="overhead">Overhead single pass · trial</option>
              <option value="overhead_consensus">Overhead consensus · trial</option>
              <option value="overhead_precision">Overhead precision · trial</option>
              <option value="hsr_precision">HSR precision · trial</option>
              <option value="dense_recovery">Dense recovery · trial</option>
            </select></label>
            {camera.scene_profile === 'parallel_precision' && <p>Detection and tracking overlap. Classification timing stays the same.</p>}
            {camera.scene_profile === 'dense_precision' && <p>Extra views near lines and gates. Review conflicting labels.</p>}
            {camera.scene_profile === 'overhead' && <p>Install VisDrone on every worker. Check counts and classes on local footage.</p>}
            {camera.scene_profile === 'overhead_consensus' && <p>Install VisDrone on every worker. When UVH finds no match, five consistent overhead views can classify a car or motorcycle. Review these estimates.</p>}
            {camera.scene_profile === 'dense' && <p>Use stricter tracking and extra classification views in crowded traffic.</p>}
            {camera.scene_profile === 'coverage' && <p>Collect extra classification views for young tracks and vehicles near a counting line.</p>}
            {camera.scene_profile === 'overhead_precision' && <p>Install VisDrone on every worker. Overlapping crops take longer. Check for missed or duplicate passages.</p>}
            {camera.scene_profile === 'hsr_precision' && <p>Extra views near lines and gates. Review recovered labels and repeat crossings.</p>}
            {camera.scene_profile === 'dense_recovery' && <p>Extra UVH-26 views for small vehicles. Check processing delay and recovered classes.</p>}
            <label>Main stream<input type="password" autoComplete="off" value={camera.main} onChange={e => change({main:e.target.value.trim()})}/></label>
            <label>Preview stream · optional<input type="password" autoComplete="off" value={camera.sub ?? ''} onChange={e => change({sub:e.target.value.trim() || null})}/></label>
            <label>Calibration ID<input value={camera.calibration_id ?? ''} onChange={e => change({calibration_id:e.target.value || null})}/></label>
            <label>Clock check · Dubai<input type="datetime-local" value={camera.sync_checked_at?.slice(0,16) ?? ''}
              onChange={e => change({sync_checked_at:e.target.value ? e.target.value + ':00+04:00' : null})}/></label>
            <label>Correction (ms)<input type="number" value={camera.clock_offset_ms ?? ''} onChange={e => change({clock_offset_ms:e.target.value ? +e.target.value : null})}/></label>
            <label>Uncertainty (ms)<input type="number" value={camera.sync_uncertainty_ms ?? ''} onChange={e => change({sync_uncertainty_ms:e.target.value ? +e.target.value : null})}/></label>
          </div>
          <GatePlan key={camera.site} camera={camera} change={change}/>
        </fieldset>
      </div>
    </div>}
    {step === 3 && <div className="dp-card">
      <h2>Verify {plan.project_id}</h2>
      <p>{included.size} of {plan.sites.length} sites · {selected.length} video cameras · {selected.filter(c => c.main).length} main streams entered.</p>
      <p>Validation runs offline. New projects start disarmed.</p>
      {!result && <button className="dp-primary" onClick={() => submit(false)}>Validate settings</button>}
      {message && <p role="alert" className="dp-error">{message}</p>}
      {result && <>
        <SummaryCard value={result}/>
        <p>Restrict access to the project folder. After creation, changes require a new project or offline commissioning before first use.</p>
        <label className="dp-check"><input type="checkbox" checked={confirmed} onChange={e => confirm(e.target.checked)}/>I checked the selected scope, camera assignments and gate layout.</label>
        <button className="dp-primary" disabled={!confirmed} onClick={() => submit(true)}>Create project</button>
      </>}
    </div>}
    <div className="dp-row dp-next">
      {step > 0 && <button onClick={() => chooseStep(step - 1)}>Back</button>}
      {step < 3 && <button className="dp-primary" onClick={() => chooseStep(step + 1)}>Next <Icon name="arrow-right" size={16}/></button>}
    </div>
  </fieldset>
}

export default function DesktopProjects() {
  const [details, show] = useState<Details>()
  const [draft, edit] = useState<Draft>()
  const [error, fail] = useState('')
  const [message, say] = useState('')
  const [busy, wait] = useState(false)
  const [query, search] = useState('')
  const [start, askStart] = useState(false)
  const [stop, askStop] = useState(false)
  async function action(fn: () => Promise<void>) {
    wait(true); fail(''); say('')
    try { await fn() }
    catch (e) { fail(e instanceof Error ? e.message : 'Project request failed. Refresh to check the latest state.') }
    finally { wait(false) }
  }
  const refresh = () => action(async () => show(await read()))
  // A hidden workspace keeps its setup draft in memory. Recheck the library
  // on return without clearing the draft, validation or pending request.
  useEffect(() => { if (!draft && !busy) void refresh() }, [])
  const current = details?.library.current
  const survey = details?.survey
  const saved = details?.library.entries.filter(item => !item.current) ?? []
  const entries = saved.filter(item => (item.project_id + ' ' + item.name).toLowerCase().includes(query.trim().toLowerCase()))
  const active = !!(current || survey?.configured || survey?.scheduler_enabled || details?.cameras.configured || details?.cameras.online)
  const hasLibrary = saved.length > 0 || !!details?.library.skipped
  const empty = !!details && !active && !hasLibrary
  const newProject = details?.permissions.includes('setup') && <button className={active || saved.length ? '' : 'dp-primary'} disabled={busy}
    onClick={() => action(async () => { edit(await request<Draft>(root + '/template')); askStart(false); askStop(false) })}>
    <Icon name="plus" size={17}/>New HSR project</button>
  return <main className="dp" data-workspace="projects">
    <div className="dp-body">
      {draft ? <Setup initial={draft} dismiss={() => edit(undefined)} created={value => {
        edit(undefined); search(''); void action(async () => {
          say(value.project_id + ' created with its schedule disarmed.')
          show(await read())
        })
      }}/> : <>
        <div className="dp-row">
          <div>{current && <small>Current project · {current.project_id}</small>}
            <h1>{current?.name ?? 'Projects'}</h1></div>
          <div className="dp-row">
            {canReturnHome() && <button disabled={busy} onClick={() => action(async () => {
              if (!confirmWorkspaceSwitch()) return
              await request('/api/desktop/workspace/home', {})
              say('Returning to workspace…')
            })}>Return to workspace</button>}
            {(!empty || error) && <button disabled={busy} onClick={refresh}><Icon name="refresh" size={17}/>Refresh</button>}
            {!empty && newProject}
          </div>
        </div>
        {error && <p role="alert" className="dp-error">{error}</p>}
        {message && <p role="status" className="dp-good">{message}</p>}
        {!details && busy && <p role="status">Loading projects…</p>}
        {empty && <section className="dp-card dp-empty">
          <h2>No saved projects</h2>
          {newProject || <p>Ask a survey lead to create a project.</p>}
        </section>}
        <div className={active && hasLibrary ? 'dp-sides' : 'dp-stack'}>
          {hasLibrary && <section className="dp-card">
            <div className="dp-row"><h2>{current ? 'Other projects' : 'Saved projects'} · {saved.length}</h2>
              {(saved.length > 1 || query) && <input type="search" aria-label="Find project" placeholder="Search name or ID" value={query} onChange={e => search(e.target.value)}/>}
            </div>
            {!!details?.library.skipped && <p className="dp-warn">Unavailable projects · {details.library.skipped}. Check folder access and configuration.</p>}
            {!!saved.length && !details?.library.can_open && <p className="dp-warn">Project switching is unavailable in this workspace.</p>}
            {details?.cameras.online && details.library.can_open && !!saved.length && <p>Switching projects leaves this recorder running.</p>}
            {!!entries.length && <div className="dp-library">
              {entries.map(item => <article className="dp-project" key={item.project_id}>
                <div><small>{item.project_id}</small><h3>{item.name}</h3></div>
                <p>{item.atc_start} · {item.cameras} {item.cameras === 1 ? 'camera' : 'cameras'} · {item.links} {item.links === 1 ? 'link' : 'links'}</p>
                {details?.library.can_open && <button disabled={busy} aria-label={'Open project ' + item.project_id} onClick={() => action(async () => {
                  if (!confirmWorkspaceSwitch()) return
                  await request(root + '/' + encodeURIComponent(item.project_id) + '/open', {})
                  say('Opening ' + item.project_id + '…')
                })}>Open project <Icon name="arrow-right" size={16}/></button>}
              </article>)}
            </div>}
            {!entries.length && query && <p>No matches.</p>}
          </section>}
          {details && active && <div className="dp-stack">
            <section className="dp-card">
              <div className="dp-row">
                <h2 className={details.cameras.online ? 'dp-good' : 'dp-warn'}>{details.cameras.online ? 'Recorder online' : 'Recorder offline'}</h2>
                {details.cameras.configured && !details.cameras.online && details.permissions.includes('operate') &&
                  (start ? <div className="dp-checks"><p>Start the recorder and reconcile existing footage? Check camera status before arming.</p>
                    <button disabled={busy} onClick={() => askStart(false)}>Cancel</button>{' '}
                    <button disabled={busy} onClick={() => action(async () => {
                      askStart(false)
                      const result = await request<{message:string}>('/api/desktop/recorder/start', {})
                      say(result.message); show(await read())
                    })}>Confirm start</button></div>
                    : <button className="dp-primary" disabled={busy} onClick={() => askStart(true)}>Start field recorder</button>)}
                {details.cameras.online && !survey?.scheduler_enabled && details.permissions.includes('operate') &&
                  (stop ? <div className="dp-checks"><p>Stop the recorder? Disarm the schedule, stop cameras and finish analysis first.</p>
                    <button disabled={busy} onClick={() => askStop(false)}>Cancel</button>{' '}
                    <button disabled={busy} onClick={() => action(async () => {
                      askStop(false)
                      const result = await request<{message:string}>('/api/desktop/recorder/stop', {})
                      say(result.message); show(await read())
                    })}>Confirm stop</button></div>
                  : <button disabled={busy} onClick={() => askStop(true)}>Stop idle recorder</button>)}
                {survey?.scheduler_enabled && !survey.configured && <strong className="dp-warn">Schedule armed</strong>}
              </div>
              {!survey?.configured && survey?.message && <p className="dp-warn">{survey.message}</p>}
              {current && <SummaryCard value={current}/>}
            </section>
            {survey?.configured && <>
              <section className="dp-card">
                <div className="dp-row"><h2>Survey status</h2><small>{current?.pilot ? 'Simulation' : 'Provisional'}</small></div>
                <div className="dp-form">
                  <div><small>Schedule</small><strong>{survey.scheduler_enabled ? 'Armed' : 'Disarmed'}</strong>
                    {!survey.scheduler_enabled && survey.schedule_ready && <small>Schedule configured</small>}</div>
                  <div><small>Class mapping</small><strong>{(survey.mapping_reference_entered ?? survey.mapping_verified) ? 'Reference entered' : 'Needs review'}</strong>
                    <small>{survey.mapping_observations_checked ? 'Observed codes match' : 'Check observed codes'}</small></div>
                  <div><small>Export</small><strong>{survey.can_export ? 'Draft export available' : 'Check issues'}</strong></div>
                </div>
                {!details.cameras.online && survey.scheduler_enabled && <p className="dp-warn">Check the recorder before the next scheduled window.</p>}
                {details.cameras.online && survey.service_online === false && <p className="dp-warn">Survey service offline. Check the recorder before scheduling.</p>}
                <DraftChecks submission={survey.submission}/>
                {!current && <StorageEstimate plan={survey.storage}/>}
                {survey.message && <p>{survey.message}</p>}
              </section>
              {!!survey.sites?.length && <Coverage sites={survey.sites}/>}
            </>}
          </div>}
        </div>
      </>}
    </div>
  </main>
}
