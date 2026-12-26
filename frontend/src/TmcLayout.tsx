import { useState } from 'react'
import { downloadJson, newRoute, nextKey, planIssue, removeGate, type Gate, type Plan, type Point, type Route } from './tmc'

export type Drawing = { target:'new'|'projection'|number|{split:number}; points: Point[] }
const corners = ['top left','top right','bottom right','bottom left']

export function TmcOverlay({ aspect, plan, drawing, place, trace, selected, highlight }: {
  aspect: number; plan: Plan; drawing: Drawing | null; place(point: Point): void
  trace?: Point[]; selected?: number; highlight?: string[]
}) {
  const w = 1000, h = w / aspect
  const poly = (points: Point[]) => points.map(([x,y]) => (x*w)+','+(y*h)).join(' ')
  return <svg className={'tmc-overlay' + (drawing ? ' is-drawing' : '')} role="img" aria-label="Gate directions and trajectory"
    viewBox={'0 0 '+w+' '+h} onClick={event => {
      if (!drawing) return
      // The SVG fits the same letterboxed source rectangle as the image or video.
      const matrix = event.currentTarget.getScreenCTM()
      if (!matrix) return
      const {x,y} = new DOMPoint(event.clientX,event.clientY).matrixTransform(matrix.inverse())
      if (x>=0 && x<=w && y>=0 && y<=h) place([Math.round(x/w*100000)/100000,Math.round(y/h*100000)/100000])
    }}>
    {plan.perspective && drawing?.target !== 'projection' &&
      <polygon points={poly(plan.perspective)} fill="#aabaff13" stroke="#b4c9ff" strokeDasharray="9 6" strokeWidth="2"/>}
    {trace && !!trace.length && <>
      <polyline points={poly(trace)} fill="none" stroke="#081a26" strokeWidth="8"/>
      <polyline points={poly(trace)} fill="none" stroke="#ffce65" strokeWidth="4"/>
      <circle cx={trace[0]![0]*w} cy={trace[0]![1]*h} r="7" stroke="black" fill="#ffce65"/>
      <rect x={trace.at(-1)![0]*w-6} y={trace.at(-1)![1]*h-6} width="12" height="12" stroke="black" fill="#ffce65"/>
    </>}
    {plan.gates.map((g,i) => {
      const x = g.line[0]!*w, y = g.line[1]!*h, a = g.line[2]!*w, b = g.line[3]!*h
      const color = g.role === 'entry' ? '#4fffd8' : g.role === 'exit' ? '#88c7ff' : '#fff'
      const polarity = (g.enter_direction === 'negative_to_positive' ? 1 : -1) * (g.role === 'exit' ? -1 : 1)
      const angle = Math.atan2(b-y,a-x)*180/Math.PI + 90*polarity
      const active = selected === i || highlight?.includes(g.name)
      return <g key={g.name} opacity={active || !highlight?.length ? 1 : .6}>
        <line x1={x} y1={y} x2={a} y2={b} stroke="#081a26" strokeWidth={active ? 9 : 6}/>
        <line x1={x} y1={y} x2={a} y2={b} stroke={color} strokeWidth={active ? 5 : 3}/>
        <circle cx={x} cy={y} r="5" fill={color} stroke="black"/>
        <path transform={'translate('+(x+a)/2+' '+(y+b)/2+') rotate('+angle+')'}
          d="M-4 -3 H11 V-9 L25 0 11 9 V3 H-4Z" fill={color} stroke="#081a26" strokeWidth="2"/>
        <text x={Math.min(w-116,x+8)} y={Math.max(22,y-10)} fill={color}>
          {g.name.length > 12 ? g.name.slice(0,11)+'…' : g.name}
        </text>
      </g>
    })}
    {drawing && <>
      <polyline points={poly(drawing.points)} fill="none" stroke="#ffd675" strokeWidth="3"/>
      {drawing.points.map(([x,y],i) => <circle key={i} cx={x*w} cy={y*h} r="7" stroke="black" fill="#ffd675"/>)}
    </>}
  </svg>
}

export function placePoint(plan: Plan, drawing: Drawing, point: Point) {
  const points = [...drawing.points,point], {target} = drawing
  if (typeof target === 'object') {
    const gate = plan.gates[target.split]
    if (!gate || gate.role==='both' || plan.kind!=='weaving') return {drawing:null,error:'Choose a one-way weaving gate.'}
    // Project the tap back onto the line. Preserve the gate direction and
    // leave just enough space for the two finite segments to be disjoint.
    const [x,y,a,b] = gate.line as [number,number,number,number]
    const length = Math.hypot(a-x,b-y)
    const t = ((point[0]-x)*(a-x)+(point[1]-y)*(b-y))/(length*length)
    const px=x+t*(a-x), py=y+t*(b-y)
    if (!Number.isFinite(t) || Math.hypot(point[0]-px, point[1]-py)>.03 ||
        Math.min(t,1-t)*length<.0101)
      return {drawing,error:'Click on the gate, at least 1% of the view away from either end.'}
    const dx=.00001*(a-x)/length, dy=.00001*(b-y)/length
    const name = nextKey('G',plan.gates.map(g=>g.name))
    const arm = nextKey('Lane group ',plan.gates.map(g=>g.arm.trim()))
    const extra={...gate,name,arm,line:[px+dx,py+dy,a,b]}
    const gates=plan.gates.map(g=>g===gate?{...g,line:[x,y,px-dx,py-dy]}:g)
    gates.push(extra)
    const routes=[...plan.routes]
    const key=gate.role==='entry'?'origin':'destination'
    for (const r of plan.routes) {
      if (r[key]!==gate.name) continue
      routes.push({...r,id:nextKey('R',routes.map(r=>r.id)),[key]:name})
    }
    return {drawing:null,plan:{...plan,gates,routes,clock_verified:false},selected:gates.length-1}
  }
  if (points.length < (target === 'projection' ? 4 : 2)) return {drawing:{target,points}}
  if (target === 'projection') return {drawing:null, plan:{...plan,perspective:points}}
  const line = points.flat()
  if (target === 'new') {
    const name = nextKey('G',plan.gates.map(g => g.name))
    const gate: Gate = { name,arm:name,role:'both',line,enter_direction:'negative_to_positive' }
    return {drawing:null, plan:{...plan,gates:[...plan.gates,gate]},selected:plan.gates.length}
  }
  return {drawing:null,plan:{...plan,gates:plan.gates.map((g,i) => i===target ? {...g,line} : g)},selected:target}
}

export function drawingHint(drawing: Drawing) {
  if (typeof drawing.target === 'object') return 'Click the lane boundary on the highlighted gate. Then check both road arms and all copied routes.'
  return drawing.target === 'projection' ? 'Mark the '+corners[drawing.points.length]+' corner of the ground square.'
    : 'Click the '+(drawing.points.length ? 'second' : 'first')+' endpoint across the traffic lane.'
}

export default function TmcLayout({ plan, update, drawing, draw, disabled, suggest, suggestions, selected, select, exportAllowed }: {
  plan: Plan; update(plan: Plan): void; drawing: Drawing | null; draw(value:Drawing | null): void
  disabled: boolean; suggest(): void; suggestions?: Gate[]; selected: number; select(index: number): void; exportAllowed: boolean
}) {
  const [fileError, setFileError] = useState('')
  const [page, setPage] = useState(0)
  const rows = 24
  const current = Math.max(0,Math.min(page,Math.ceil(plan.routes.length / rows)-1))
  const offset = current * rows
  const active = plan.gates[selected], next = newRoute(plan)
  const amend = (patch: Partial<Plan>) => update({...plan,...patch})
  const edit = (patch: Partial<Gate>) => amend({gates:plan.gates.map((g,i) => i === selected ? {...g,...patch} : g)})
  const route = (index: number,patch: Partial<Route>) => amend({routes:plan.routes.map((r,i) => i === index ? {...r,...patch} : r)})
  const addSuggested = (extra: Gate[]) => {
    const gates = [...plan.gates]
    for (const g of extra) {
      if (gates.some(v => v.line.every((x,i) => x === g.line[i]))) continue
      const name = gates.some(v => v.name.toLowerCase() === g.name.toLowerCase()) ? nextKey('G',gates.map(v => v.name)) : g.name
      gates.push({...g,name})
    }
    if (gates.length > plan.gates.length) {
      select(plan.gates.length); amend({gates})
    }
  }
  function readPlan(text: string) {
    const parsed: Plan = JSON.parse(text)
    const error = planIssue(parsed)
    if (error) throw new Error(error)
    if (plan.gates.length && !window.confirm('Replace this layout and its routes with the selected file?')) return
    // A reused plan does not certify the clock of a different recording.
    update({...parsed,clock_verified:false,clock_offset_ms:0})
    select(0); setPage(0)
  }
  return <aside className="tmc-card tmc-layout" aria-label="Layout editor">
    <div className="tmc-row"><h3>Lane gates · {plan.gates.length}</h3>
      {exportAllowed && <button disabled={!!planIssue(plan)} onClick={() => downloadJson('tmc-layout.json',plan)}>Save JSON</button>}
      <label className="tmc-file">Load JSON<input type="file" accept=".json,application/json" aria-label="Load TMC layout"
        disabled={disabled || !!drawing} onChange={async e => {
          const file = e.currentTarget.files?.[0]; e.currentTarget.value = ''
          if (!file) return
          setFileError('')
          try {
            if (file.size > 4*1024*1024) throw new Error('Choose a TMC plan up to 4 MiB.')
            readPlan(await file.text())
          } catch (e) { setFileError(e instanceof Error ? e.message : 'Invalid gate plan.') }
        }}/></label></div>
    {fileError && <p className="dr-alert" role="alert">{fileError}</p>}
    {drawing && <div className="tmc-row"><p className="dr-accent" role="status">{drawingHint(drawing)}</p>
      <button onClick={() => draw(null)}>Cancel drawing</button></div>}
    <fieldset disabled={disabled || !!drawing}>
      <div className="tmc-row">
        <button className="dr-save" onClick={() => draw({target:'new',points:[]})}>Draw gate</button>
        <button onClick={suggest}>Suggest gates</button>
        <select aria-label="Study type" value={plan.kind} onChange={e => amend({kind:e.target.value as Plan['kind']})}>
          <option value="turning">Turning</option><option value="weaving">Weaving</option>
        </select>
      </div>
      {suggestions && <div className="tmc-suggestions">
        <p>{suggestions.length ? 'Add suggested lines from observed paths, then verify every direction and role.' :
          'Too few consistent paths. Draw the lane gates on the recording.'}</p>
        {suggestions.length > 0 && <div className="tmc-row">
          {suggestions.map(g => <button key={g.name} disabled={plan.gates.some(v => v.line.every((x,i) => x === g.line[i]))}
            onClick={() => addSuggested([g])}>+ {g.name}</button>)}
          <button onClick={() => addSuggested(suggestions)}>Add all</button>
        </div>}
      </div>}
      {!plan.gates.length && <p>Pause at a clear frame. Place one line across each lane group before the split and after each exit.</p>}
      {!!plan.gates.length && <div className="tmc-row tmc-gates">
        {plan.gates.map((g,i) => <button key={g.name} aria-pressed={selected === i} data-role={g.role} onClick={() => select(i)}>{g.name}</button>)}
      </div>}
      {active && <>
        <div className="tmc-grid">
          <label>Road arm<input value={active.arm} maxLength={64} onChange={e => edit({arm:e.target.value})}/></label>
          <label>Role<select value={active.role} onChange={e => edit({role:e.target.value as Gate['role']})}>
            <option value="entry">Entry</option><option value="exit">Exit</option><option value="both">Both</option>
          </select></label>
        </div>
        <div className="tmc-row"><button onClick={() => edit({enter_direction:active.enter_direction==='negative_to_positive'?'positive_to_negative':'negative_to_positive'})}>Flip arrow</button>
          <button onClick={() => draw({target:selected,points:[]})}>Redraw {active.name}</button>
          <button onClick={() => {
            if (plan.routes.some(r => r.origin===active.name || r.destination===active.name) && !window.confirm('Remove this gate and all routes using it?')) return
            update(removeGate(plan,selected)); select(Math.max(0,selected-1))
          }}>Remove</button></div>
        {plan.kind==='weaving' && active.role!=='both' && <>
          <button onClick={() => draw({target:{split:selected},points:[]})}>Split at lane boundary</button>
          <p>Creates a second lane group and copies this gate's routes. Rename both arms, remove impossible connections and verify directions.</p>
        </>}
        <details><summary>Gate coordinates</summary>
          <div className="tmc-grid tmc-coords">{active.line.map((v,i) =>
            <label key={i}>{['X1','Y1','X2','Y2'][i]}<input type="number" min="0" max="1" step=".001" value={Number.isFinite(v) ? v : ''}
              onChange={e => edit({line:active.line.map((n,j) => i===j ? e.target.valueAsNumber : n)})}/></label>)}</div>
        </details>
      </>}
      <div className="tmc-row tmc-section"><h3>Permitted routes · {plan.routes.length}</h3>
        <button disabled={!next} onClick={() => {
          if (next) { setPage(Math.floor(plan.routes.length / rows)); amend({routes:[...plan.routes,next]}) }
        }}>Add route</button></div>
    </fieldset>
    {plan.routes.length > rows && <div className="dr-pager">
      <button aria-label="Previous routes" disabled={!current} onClick={() => setPage(current-1)}>‹</button>
      <span>{offset+1}–{Math.min(offset+rows,plan.routes.length)} of {plan.routes.length}</span>
      <button aria-label="Next routes" disabled={offset+rows>=plan.routes.length} onClick={() => setPage(current+1)}>›</button>
    </div>}
    <fieldset disabled={disabled || !!drawing}>
      {!plan.routes.length && <p>Choose an entry and exit for each allowed movement. Use separate gates on one arm for U-turns.</p>}
      {plan.routes.slice(offset,offset+rows).map((r,index) => <div key={r.id} className="tmc-route">
        <strong>{r.id}</strong>
        {(['origin','destination'] as const).map(field => <label key={field}>{field === 'origin' ? 'From' : 'To'}
          <select aria-label={r.id+' '+field} value={r[field]} onChange={e => route(offset+index,{[field]:e.target.value})}>
            {plan.gates.map(g => <option key={g.name} value={g.name} disabled={g.role === (field === 'origin' ? 'exit' : 'entry')}>{g.name} · {g.arm}</option>)}
          </select>
        </label>)}
        <button aria-label={'Remove '+r.id} onClick={() => amend({routes:plan.routes.filter((_,j) => offset+index!==j)})}>×</button>
        <label className="tmc-turn">Movement<input aria-label={r.id+' movement'} list="tmc-turn-options" value={r.turn} maxLength={64} onChange={e => route(offset+index,{turn:e.target.value})}/></label>
        <label className="tmc-check"><input type="checkbox" checked={r.blind} onChange={e => route(offset+index,{blind:e.target.checked})}/>Blind</label>
      </div>)}
      <datalist id="tmc-turn-options">{['Left','Through','Right','U-turn','Slip road','Weaving'].map(t => <option key={t}>{t}</option>)}</datalist>
      <details className="tmc-section"><summary>Timing and perspective</summary>
        <div className="tmc-grid">
          <label>Max travel (s)<input type="number" min=".1" max="86400" step=".1" value={Number.isFinite(plan.max_travel_seconds) ? plan.max_travel_seconds : ''}
            onChange={e => amend({max_travel_seconds:e.target.valueAsNumber})}/></label>
          <label>Clock correction (ms)<input type="number" step="1" value={Number.isFinite(plan.clock_offset_ms) ? plan.clock_offset_ms : ''}
            onChange={e => amend({clock_offset_ms:e.target.valueAsNumber,clock_verified:false})}/></label>
        </div>
        <label className="tmc-check"><input type="checkbox" checked={plan.clock_verified} onChange={e => amend({clock_verified:e.target.checked})}/>I verified this recording’s date, clock and offset</label>
        <p>For perspective correction, mark a known square on the ground around all gates. Start at top left, then move clockwise. Leave off without reliable control points.</p>
        <div className="tmc-row">
          <button onClick={() => draw({target:'projection',points:[]})}>{plan.perspective ? 'Redraw ground square' : 'Mark ground square'}</button>
          {plan.perspective && <button onClick={() => amend({perspective:null})}>Clear correction</button>}
        </div>
      </details>
    </fieldset>
  </aside>
}
