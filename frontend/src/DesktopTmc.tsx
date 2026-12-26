import { useEffect, useRef, useState } from 'react'
import DesktopEvidence from './DesktopEvidence'
import type { LayerOptions } from './desktopOverlay'
import TmcLayout, { drawingHint, placePoint, TmcOverlay, type Drawing } from './TmcLayout'
import TmcDecision from './TmcDecision'
import TmcReports from './TmcReports'
import TmcItc, { LayoutScope } from './TmcItc'
import {
  canEditTmc, clipFor, clipUrl, dubai, emptyPlan, labelRoute, planIssue, tmcRequest, tmcUrl,
  type Anchor, type Events, type Gate, type Job, type Journey, type Plan, type Source,
} from './tmc'
import './DesktopTmc.css'

const filters = {all:'All events',movement:'Movements',exception:'Exceptions',unstable:'Sensitive to gate shift',
  pending:'Pending',accept:'Accepted',reject:'Rejected',unknown:'Unknown class in draft',
  lane_review:'Lane assignments to check',recovery:'Recovery candidates',recovered:'Recovered crossings',proposed:'Proposed classes'}
const initial = { filter:'all',route:'',cursor:0 }
const text = (error: unknown) => error instanceof Error ? error.message : 'Unable to complete this action.'
type Tab = 'Layout'|'Review'|'Reports'|'ITC checks'
type Props = {base:string; shift:string; permissions:string[]; reviewer:string}

export default function DesktopTmc({ base, shift, permissions, reviewer }: Props) {
  const [source, setSource] = useState<Source>()
  const [tab, setTab] = useState<Tab>('Layout')
  const [plan, setPlan] = useState<Plan>(emptyPlan())
  const [dirty, setDirty] = useState(false)
  const [sensitive, setSensitive] = useState(true)
  const [newDraft, setNewDraft] = useState(false)
  const [drawing, draw] = useState<Drawing | null>(null)
  const [gate, selectGate] = useState(0)
  const [suggestions, setSuggestions] = useState<Gate[]>()
  const [job, setJob] = useState<Job>()
  const [events, show] = useState<Events>()
  const [query, setQuery] = useState(initial)
  const [row, selectRow] = useState(0)
  const [manual, setManual] = useState('')
  const [part, openClip] = useState(0)
  const [cue, seek] = useState<{seconds:number;frame?:number;event?:string;track?:number}>({seconds:0})
  const [rate, setRate] = useState(1)
  const [layers, setLayers] = useState<LayerOptions>({boxes:true, ids:true, focus:false, classes:false, reviewed:true})
  const [busy, setBusy] = useState('')
  const [error, fail] = useState('')
  const [notice, inform] = useState('')
  const [refresh, retry] = useState(0)
  const submitting = useRef(false)
  const requestId = useRef('')
  const reopenId = useRef('')
  const frameClock = useRef<() => number | null>(null)
  const root = useRef<HTMLElement>(null)
  const editable = canEditTmc(permissions)
  const running = job?.status === 'running'
  const clip = source?.clips[part]
  const selected = tab === 'Review' && !manual ? events?.items[row] : undefined
  const itemPath = (id:string) => 'jobs/'+encodeURIComponent(id)
  const url = (path:string, params?:Record<string,string>) => tmcUrl(base,shift,path,params)
  const href = (path:string) => url(itemPath(job!.job_id)+'/'+path)
  const available = !dirty && !!job?.summary && !running
  const blocked = !!busy
  const issue = planIssue(plan)

  function savedDecision() {
    return !root.current?.querySelector('.tmc-decision[data-workspace-draft]') ||
      window.confirm('Discard this unsaved movement decision?')
  }
  function applyJob(next:Job) {
    setJob(next)
    setSource(current => current && ({...current,
      jobs:[{job_id:next.job_id,status:next.status,revision:next.revision,created:next.created,queued:next.queued},
        ...current.jobs.filter(x => x.job_id !== next.job_id)]}))
  }
  function change(layout:Plan) {
    requestId.current=''
    setPlan(layout); setDirty(true); fail(''); inform('')
  }
  function openPart(index:number,anchor?:Anchor,item?:Journey,side?:'entry'|'exit') {
    if (!source?.clips[index]) { fail('The evidence frame does not match this shift. Refresh the shift.'); return }
    if (manual && manual!==source.clips[index].session_id) {
      if (!savedDecision()) return
      setManual(source.clips[index].session_id)
    }
    const track = item?.recovery ? (side==='exit' ? item.recovery.exit_track_id : item.recovery.entry_track_id) : item?.track_id
    openClip(index); seek({seconds:anchor?.seek ?? 0,frame:anchor?.index,event:item?.id,track})
  }
  function jump(item:Journey,anchor:Anchor,side:'entry'|'exit') {
    if (source) openPart(clipFor(source.clips,item.session_id,anchor),anchor,item,side)
  }
  function visit(item:Journey,index:number) {
    selectRow(index)
    const anchor = item.entry_clip ?? item.exit_clip
    if (anchor) jump(item,anchor,item.entry_clip ? 'entry' : 'exit')
  }
  async function task(label:string, run:()=>Promise<void>) {
    if (submitting.current) return
    submitting.current=true
    setBusy(label); fail(''); inform('')
    try { await run() } catch(e) { fail(text(e)) }
    finally { setBusy(''); submitting.current=false }
  }
  // Use one keyed instance per camera, workspace and shift. A stale response
  // can only update its own instance. Activity reconnects without losing edits.
  useEffect(() => {
    if (source) return
    const controller = new AbortController()
    setBusy('Checking saved trajectories…'); fail('')
    tmcRequest<Source>(url('source'),undefined,controller.signal).then(data => {
      if (controller.signal.aborted) return
      if (!data.clips.length) throw new Error('No archived clips in this shift.')
      setSource(data); setPlan(data.plan ?? {...emptyPlan(),kind:data.itc?.site?.kind ?? 'turning'})
    }).catch(e => { if (!controller.signal.aborted) fail(text(e)) })
      .finally(() => { if (!controller.signal.aborted) setBusy('') })
    return () => controller.abort()
  },[refresh])

  async function loadJob(id:string,keepPage=false) {
    const next = await tmcRequest<Job>(url(itemPath(id)))
    if (next.job_id!==id) throw new Error('The selected recount changed.')
    applyJob(next); setPlan(next.plan); setSensitive(next.sensitivity); setManual('')
    draw(null); selectGate(0); setDirty(false); setSuggestions(undefined)
    show(undefined); setNewDraft(next.status==='frozen'); requestId.current=''; reopenId.current=''
    if (!keepPage) { setQuery({...initial}); selectRow(0) }
    setTab(next.summary ? 'Review' : 'Layout')
  }
  function openJob(id:string) {
    if (!savedDecision() || ((dirty || drawing) && !window.confirm('Replace the unsaved gate plan with this recount?'))) return
    void task('Opening recount…',() => loadJob(id))
  }
  function resume(mode:'reopen'|'retry') {
    if (!job || !editable || dirty || drawing || blocked) return
    const reopen = mode==='reopen'
    if (reopen && !reopenId.current) reopenId.current=crypto.randomUUID()
    void task(reopen ? 'Creating editable copy…' : 'Retrying recount…',async () => {
      const result = await tmcRequest<{job_id:string}>(href(mode),{
        revision:job.revision,...(reopen && {request_id:reopenId.current}),
      })
      await loadJob(result.job_id,reopen && tab==='Review')
      if (reopen) inform('Editable copy created with prior decisions. The frozen draft is preserved. Validate this copy separately.')
    })
  }
  function submit() {
    if (!source || issue || !editable || blocked || drawing || (running && !dirty && !newDraft)) return
    if (newDraft && !requestId.current) requestId.current=crypto.randomUUID()
    void task('Starting recount…',async () => {
      const result = await tmcRequest<{job_id:string}>(url('jobs'),{
        source_id:source.source_id,plan,sensitivity:sensitive,...(newDraft && {request_id:requestId.current}),
      })
      await loadJob(result.job_id)
    })
  }
  useEffect(() => {
    if (!job || !running || busy) return
    const controller = new AbortController()
    let timer:number
    async function poll(id:string) {
      try {
        const next = await tmcRequest<Job>(url(itemPath(id)),undefined,controller.signal)
        if (controller.signal.aborted) return
        if (next.job_id!==id) throw new Error('The selected recount changed.')
        applyJob(next)
        if (next.status==='running') timer=window.setTimeout(() => void poll(id),1250)
        else if (next.summary && !dirty && !drawing && !newDraft) setTab('Review')
      } catch (e) { if (!controller.signal.aborted) fail(text(e)+' Retry to reconnect to this recount.') }
    }
    timer=window.setTimeout(() => void poll(job.job_id),450)
    return () => { clearTimeout(timer); controller.abort() }
  },[job?.job_id,running,refresh,busy,dirty,!!drawing,newDraft])

  function suggest() {
    if (!source) return
    void task('Finding consistent entry and exit paths…',async () => {
      const result = await tmcRequest<{suggestions:Gate[];session_id:string}>(url('suggest'),{source_id:source.source_id})
      setSuggestions(result.suggestions)
      const index=source.clips.findIndex(c=>c.session_id===result.session_id)
      if (index>=0 && source.clips[part]?.session_id!==result.session_id) openPart(index)
    })
  }
  useEffect(() => {
    if (tab!=='Review' || !available || !source || !job || manual || events?.revision===job.revision) return
    const controller = new AbortController()
    const params = {cursor:String(query.cursor),filter:query.filter,...(query.route && {route_id:query.route})}
    show(undefined)
    tmcRequest<Events>(url(itemPath(job.job_id)+'/events',params),undefined,controller.signal).then(data => {
      if (controller.signal.aborted) return
      if (data.revision!==job.revision) throw new Error('This recount has changed. Reopen the saved recount before continuing.')
      if (!data.items.length && query.cursor>0) { setQuery({...query,cursor:0}); return }
      show(data)
      const index = Math.max(0,Math.min(row,data.items.length-1))
      if (data.items[index]) visit(data.items[index],index)
    }).catch(e => { if (!controller.signal.aborted) fail(text(e)) })
    return () => controller.abort()
  },[job?.job_id,job?.revision,query,tab,available,refresh,manual])

  function action(endpoint:string, payload:object) {
    if (!job) return
    void task('Saving revision…',async () => {
      const result = await tmcRequest<{revision:number}>(href(endpoint),{...payload,revision:job.revision})
      const next = await tmcRequest<Job>(url(itemPath(job.job_id)))
      if (next.job_id!==job.job_id || next.revision!==result.revision) throw new Error('The draft changed. Reopen the recount.')
      applyJob(next)
      if (endpoint==='freeze') setNewDraft(true)
      if (endpoint==='manual') { setManual(''); show(undefined); setQuery({...initial,filter:'accept'}); selectRow(0) }
      inform(({freeze:'Draft frozen',decisions:'Decision saved',validate:'Validation saved',manual:'Missed journey saved'}[endpoint] || 'Saved')+' · Revision '+next.revision)
    })
  }
  function filter(next:typeof initial) {
    if (!savedDecision()) return
    setManual(''); setQuery(next); selectRow(0); show(undefined); setTab('Review')
  }
  function inspect(route:string, mode='all') {
    filter({...initial,route,filter:mode})
  }
  const media = clip ? clipUrl(base,shift,clip) : ''
  const sameSession = selected?.session_id===clip?.session_id
  const focusTrack = selected && cue.event===selected.id ? cue.track : selected?.track_id
  const captureTime = () => (manual || selected?.session_id)===clip?.session_id ? frameClock.current?.() ?? null : null
  return <section ref={root} className="tmc" aria-label="Turning movement counts" aria-busy={!!busy}
    data-workspace-draft={dirty || drawing ? 'Review Studio (turning layout)' : undefined}>
    <div className="tmc-nav tmc-row">
      <h2>Turning movement counts</h2>
      {source && <>
        <nav className="tmc-row" aria-label="Recount steps">
          {(['Layout','Review','Reports','ITC checks'] as const).map(t => <button key={t} disabled={!!busy || (t!=='Layout' && !available)}
            aria-pressed={tab===t} onClick={() => { if (t!==tab && savedDecision()) { draw(null); setManual(''); setTab(t); inform('') } }}>{t}</button>)}
        </nav>
        {source.jobs.length > 0 && <>
          <select aria-label="Saved recount" disabled={blocked} value={dirty ? '' : job?.job_id ?? ''}
            onChange={e => openJob(e.target.value)}>
            <option value="" disabled>Open saved recount ({source.jobs.length})</option>
            {source.jobs.map(j => <option key={j.job_id} value={j.job_id}>{dubai(j.created)} · {j.queued ? 'queued' : j.status} · {j.job_id.slice(0,6)} / {j.revision}</option>)}
          </select>
          {job && !running && <button disabled={!!busy} onClick={() => openJob(job.job_id)}>Reload recount</button>}
          {editable && !dirty && !drawing && job?.status==='frozen' &&
            <button className="dr-save" disabled={blocked} onClick={() => resume('reopen')}
              title="Copy decisions and history to an editable draft. Keep the frozen version unchanged.">Reopen for editing</button>}
          {editable && !dirty && !drawing && job?.status==='failed' &&
            <button className="dr-save" disabled={blocked} onClick={() => resume('retry')}>Retry recount</button>}
        </>}
        {(!source.continuous || job?.context?.continuous===false) && <strong className="dr-warn">Check session breaks</strong>}
      </>}
    </div>
    {busy && <p role="status" className="dr-note">{busy}</p>}
    {running && job && <div className="tmc-row">
      <progress max={100} value={job.queued ? undefined : job.progress}/>
      <span>{job.queued ? 'Recount queued' : 'Replaying saved observations · '+job.progress+'%'}</span>
      <small>You can switch recounts or edit a new layout.</small>
    </div>}
    {error && <div className="tmc-row"><p role="alert" className="dr-alert">{error}</p>
      {(!source || running) && <button onClick={() => { fail(''); retry(refresh+1) }}>Retry</button>}</div>}
    {notice && <p role="status" className="dr-note">{notice}</p>}
    {job?.error && !dirty && <p className="dr-alert" role="alert">{job.error}</p>}
    {source && clip && (tab==='ITC checks' && job ? <TmcItc job={job} busy={!!busy} inspect={inspect}
      layout={()=>setTab('Layout')} reports={()=>setTab('Reports')}/> :
    tab==='Reports' && job ? <TmcReports source={source} job={job} busy={!!busy} permissions={permissions}
      action={action} href={href} inspect={inspect} checks={()=>setTab('ITC checks')}/> :
    <div className={'tmc-work '+(tab==='Review'?'tmc-review':'')}>
      {tab==='Review' && job && <aside className="tmc-card tmc-list">
        {editable && job.status==='review' && <button disabled={!!busy} aria-pressed={!!manual}
          onClick={() => { if (savedDecision()) { setManual(manual ? '' : clip.session_id); inform('') } }}>
          {manual ? 'Cancel addition' : 'Add missed journey'}</button>}
        <select aria-label="Event filter" disabled={!!busy} value={query.filter} onChange={e => filter({...query,filter:e.target.value,cursor:0})}>
          {Object.entries(filters).map(([key,name]) => <option key={key} value={key}>{name}</option>)}
        </select>
        <select aria-label="Route filter" disabled={!!busy} value={query.route} onChange={e => filter({...query,route:e.target.value,cursor:0})}>
          <option value="">All routes</option>{job.plan.routes.map(r => <option key={r.id} value={r.id}>{labelRoute(r)}</option>)}
        </select>
        {events ? <>
          <div className="dr-rows">
            {events.items.map((e,i) => <button key={e.id} disabled={!!busy} aria-pressed={selected===e}
              onClick={() => { if (!manual && i===row || savedDecision()) {
                if (manual) { setManual(''); selectRow(i); show(undefined) } else visit(e,i)
              } }}>
              <strong>{e.track_id ? '#'+e.track_id : 'Manual'} · {e.ordinal}</strong><b className={e.kind==='exception'?'dr-warn':'dr-accent'}>{e.route_id ?? 'Check'}</b>
              <small>{e.recovery ? 'Candidate #'+e.recovery.entry_track_id+' → #'+e.recovery.exit_track_id
                : e.kind==='exception' ? e.reason?.replaceAll('_',' ') : e.origin+' → '+e.destination}</small>
              <small>{e.vehicle_class} · {e.decision}{e.unstable?' · Shift risk':''}</small>
              {e.recovered && <small className="dr-warn">Recovered {e.recovered}</small>}
              {e.class_proposal && <small className="dr-accent">Proposed {e.class_proposal}</small>}
            </button>)}
            {!events.items.length && <p>No events in this selection.</p>}
          </div>
          <div className="dr-pager">
            <button disabled={!!busy || !query.cursor} aria-label="Previous events" onClick={() => filter({...query,cursor:Math.max(0,query.cursor-50)})}>‹</button>
            <span>{events.items.length ? (query.cursor+1)+'–'+(query.cursor+events.items.length)+' of ' : ''}{events.total}</span>
            <button disabled={!!busy || events.next_cursor==null} aria-label="Next events" onClick={() => filter({...query,cursor:events.next_cursor!})}>›</button>
          </div>
        </> : !error && <p>Loading events…</p>}
      </aside>}
      <section className="tmc-card dr-player">
        <div className="tmc-row">
          <select aria-label="Evidence clip" value={part} onChange={e => openPart(+e.target.value)}>
            {source.clips.map((c,i) => <option key={i} value={i}>Clip {c.seq+1} · {dubai(c.started)} Dubai</option>)}
          </select>
          <small>{clip.frames.toLocaleString()} frames · Session +{(clip.start_us/1e6).toFixed(3)} s</small>
        </div>
        <div className="dr-cinema">
          <DesktopEvidence key={media} clip={clip} session={clip.session_id} sessionOffsetUs={clip.start_us}
            selected={(sameSession && focusTrack) || -1} frameClock={frameClock}
            videoUrl={media} overlayUrl={media.replace('?', '/overlay?')} stillUrl={i => clipUrl(base,shift,clip,i)}
            cue={cue} options={layers} update={setLayers} rate={rate} setRate={setRate}
            previous={part>0 ? () => openPart(part-1) : undefined}
            next={part+1<source.clips.length ? () => openPart(part+1) : undefined}
            annotation={aspect => <TmcOverlay aspect={aspect} plan={plan} drawing={drawing} selected={tab==='Layout'?gate:undefined}
              trace={sameSession && !selected?.recovery ? selected?.path : undefined} highlight={selected ? [selected.origin ?? '',selected.destination ?? ''] : undefined}
              place={point => {
                if (!drawing || blocked || !editable) return
                const next = placePoint(plan,drawing,point)
                draw(next.drawing)
                fail(next.error ?? '')
                if (next.plan) {
                  change(next.plan)
                  if (typeof drawing.target === 'object')
                    inform('Gate split. Confirm lane groups and permitted routes, then verify the clock again.')
                }
                if (next.selected != null) selectGate(next.selected)
              }}/>}/>
          {drawing && <p className="dr-accent">{drawingHint(drawing)}</p>}
        </div>
        <p className="tmc-key"><span>Entry</span><span>Exit</span><span>Both · arrow points in</span>
          {sameSession && selected && !selected.recovery && <span>Observed path</span>}
          {sameSession && selected?.recovery && <span>Focus #{focusTrack}</span>}</p>
        {selected && !sameSession && <p className="dr-warn">Another session is displayed. Jump to the selected entry or exit to verify this vehicle.</p>}
        {tab==='Layout' ? <>
          <div className="tmc-row">
            <label className="tmc-check"><input type="checkbox" checked={sensitive} disabled={!editable || blocked}
              onChange={e => { setSensitive(e.target.checked); change(plan) }}/>Test ±1% gate shifts</label>
            {source.jobs.length>0 && <label className="tmc-check"><input type="checkbox" checked={newDraft} disabled={!editable || blocked}
              onChange={e => { setNewDraft(e.target.checked); requestId.current='' }}/>New independent draft</label>}
            {editable && <button className="dr-save" disabled={blocked || !!drawing || !!issue || (running && !dirty && !newDraft)} onClick={submit}>Run recount</button>}
          </div>
          {issue && <p>{issue}</p>}
          {!editable && <p>Read-only access. Open a saved recount to inspect movements.</p>}
          {editable && newDraft && <p>A new independent recount starts without prior decisions.</p>}
          <p>{plan.clock_verified ? 'Verified clock · '+plan.clock_offset_ms+' ms' : 'Elapsed reporting until clock verification'}
            {plan.perspective && ' · Perspective correction enabled'} · Original results stay unchanged.</p>
          <LayoutScope scope={job?.itc ?? source.itc} plan={plan}/>
        </> : job && <>
          <p>{job.summary?.total} draft movements · {job.summary?.exceptions} open exceptions · {job.summary?.unknown} unknown class</p>
          <details><summary>Quality diagnostics</summary>
            <p>{job.sensitivity ? 'Includes ±1% gate checks.' : 'Gate sensitivity was off.'}</p>
            {Object.entries(job.quality).map(([k,n]) => <p key={k}>{k.replaceAll('_',' ')} · {n}</p>)}
          </details>
        </>}
      </section>
      {tab==='Layout' ? <TmcLayout key={job?.job_id} plan={plan} update={change} disabled={blocked || !editable} drawing={drawing} draw={draw}
        suggest={suggest} suggestions={suggestions} selected={gate} select={selectGate} exportAllowed={permissions.includes('export')}/> :
        manual && job ? <TmcDecision key={'manual/'+manual} job={job} source={source} session={manual}
          changeSession={s => openPart(source.clips.findIndex(c => c.session_id===s))}
          reviewer={reviewer} busy={!!busy} editable={editable} captureTime={captureTime} update={body => action('manual',body)}/> :
        selected && job ? <TmcDecision key={selected.id+'/'+job.revision} item={selected} job={job} source={source}
          reviewer={reviewer} busy={!!busy} editable={editable} captureTime={captureTime} jump={(anchor,side) => jump(selected,anchor,side)}
          update={body => action('decisions',body)}/> : <aside className="tmc-card"><p>Choose an event to inspect both crossings.</p></aside>}
    </div>)}
  </section>
}
