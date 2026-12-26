import { useEffect, useRef, useState } from 'react'
import { Icon } from './ui/icons'
import './DesktopReview.css'
import DesktopImports from './DesktopImports'
import DesktopEvidence from './DesktopEvidence'
import DesktopTmc from './DesktopTmc'
import TmcCampaign from './TmcCampaign'
import { classNames, detailCodes, legacyCodes, needsReference, reviewGuidance, voteSummary, type LayerOptions } from './desktopOverlay'

type User = { name: string; reviewer: string; role: string; permissions: string[] }
type Camera = { camera_id: string; name: string; scene?: string }
type TestRun = {
  id: string; order: number; name: string; saved: string; cameras: number; hsr: boolean
  tracks: number; crossings: number; unknown_crossings: number; fps: number | null
}
type Source = { cameras: Camera[]; message?: string; configured?: boolean; hsr_project?: boolean }
type TestLibrary = { entries: TestRun[]; skipped: number }
type Shift = { shift_id: string; start_utc: string; segments: number; incomplete: number }
type Clip = {
  sha: string; epoch: string; seq: number; started: string; duration: number; frames: number; origin: string
}
type Crossing = Clip & { ordinal: number; utc: string; direction: string; seek: number }
type Item = Clip & {
  session_id: string; track_id: number; automatic: string; manual: string | null
  revision: number; reviewer: string | null; conflict: number; movements: number; repeat_crossing: number
  frame_index: number; frame: { box: number[] } | null; first_frame: number; last_frame: number
  itc_auto?: string; itc_class?: string; itc_reason?: string; native_label?: string | null; native_votes?: string
  tracking_type?: string; observed_frames?: number
  review_hint?: {
    source: 'visdrone'; category: 'car' | 'van' | 'truck' | 'bus' | 'motorcycle'
    views: number; span_us: number; min_confidence: number; first_frame: number; last_frame: number
  }
  uvh_evidence?: {
    primary: number; extra: number; unmatched: number; unmapped: number
    weak: number; strong: number; family_conflicts: number; supplemental_conflicts: number
  }
  reason: string; support: number; eligible: number; events: Crossing[]; clips: Clip[]
  revisions: { label: string; reviewer: string; saved: string; revision: number; reviewer_evidence?: string | null }[]
}
type Page = {
  scope: { shift_id: string; camera_id: string; site?: string; tracks: number; events: number }
  reviewed: number; unknown: number; unknown_crossings: number
  itc_pending?: number
  unknown_crossings_by_tracker?: Record<string, number>
  cursor: number; total: number; items: Item[]; next_cursor: number | null
}
const libraryPath = '/api/desktop/test-runs'
const sourcePath = (id: string) => id ? libraryPath + '/' + encodeURIComponent(id) + '/field' : '/api/field'
const modes = { all: 'All tracks', crossings: 'Line crossings', unclassified_crossings: 'Unknown crossings', unknown: 'Unknown class', conflict: 'Conflicts',
  itc_pending: 'ITC review needed', repeats: 'Repeat crossings', movements: 'Survey movements', reviewed: 'Reviewed' }
const local = (utc: string, full = false) => new Date(utc).toLocaleString('en-GB', {
  timeZone: 'Asia/Dubai', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
  ...(full ? { dateStyle: undefined, day: '2-digit', month: 'short', year: 'numeric' } as const : {}),
})
const shiftTitle = (s: Shift) => local(s.start_utc, true) + ' · ' + s.segments +
  (s.segments === 1 ? ' clip' : ' clips') + (s.incomplete ? ' · Processing' : '')
const identity = (item: Item) => item.session_id + '/' + item.track_id
const finalClass = (item: Item) => item.manual ?? item.automatic
const errorText = (error: unknown) => error instanceof Error ? error.message : 'Request failed.'
const query = (shift: string) => '?shift_id=' + encodeURIComponent(shift)
const evidencePath = (base: string, shift: string, clip: Clip, frame?: number) =>
  base + '/studio/' + encodeURIComponent(clip.epoch) + '/' + clip.seq + (frame == null ? '' : '/frame') +
    query(shift) + '&sha=' + encodeURIComponent(clip.sha) + (frame == null ? '' : '&index=' + frame)

async function request<T>(url: string, body?: object): Promise<T> {
  const result = await fetch(url, {
    mode: 'same-origin', cache: 'no-store', redirect: 'error', signal: AbortSignal.timeout(95000),
    ...(body && { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
  })
  const data = await result.json()
  if (!result.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Unable to read this evidence.')
  return data
}

type PlayerProps = {
  item: Item; base: string; shift: string; options: LayerOptions; update: (next: LayerOptions) => void
}
function Player({ item, base, shift, options, update }: PlayerProps) {
  const first = item.events[0]
  const [clip, setClip] = useState<Clip>(first ?? item)
  const [cue, setCue] = useState<{seconds: number; frame?: number}>({
    seconds:first?.seek ?? item.frame_index * item.duration / item.frames,
  })
  const [rate, setRate] = useState(1)
  const before = item.clips.find(c => c.seq === clip.seq - 1)
  const after = item.clips.find(c => c.seq === clip.seq + 1)
  function jump(next: Clip, seconds = 0, frame?: number) {
    setClip(next)
    setCue({ seconds, frame })
  }
  const videoUrl = evidencePath(base,shift,clip)
  const overlayUrl = videoUrl.replace('?', '/overlay?')
  return <section className="dr-player" aria-label="Recorded evidence">
    <header><h2>Clip {clip.seq + 1}</h2><span>{local(clip.started, true)} · Dubai time</span></header>
    <div className="dr-cinema">
      <DesktopEvidence key={videoUrl} clip={clip} session={item.session_id} selected={item.track_id}
        videoUrl={videoUrl} overlayUrl={overlayUrl} stillUrl={i => evidencePath(base,shift,clip,i)}
        cue={cue} options={options} update={update} rate={rate} setRate={setRate}
        previous={before ? () => jump(before) : undefined} next={after ? () => jump(after) : undefined}/>
    </div>
    {(item.events.length > 0 || item.frame_index >= 0) && <div className="dr-timeline" role="group" aria-label="Jump to evidence">
      {item.events.map(event => <button key={event.ordinal} onClick={() => jump(event, event.seek)}
        title={event.utc}><span>{local(event.utc)}</span> · {event.direction.replaceAll('_', ' ')} · Clip {event.seq + 1}</button>)}
      {item.frame_index >= 0 && <button onClick={() => jump(item, 0, item.frame_index)}>
        Evidence frame · Clip {item.seq + 1}</button>}
    </div>}
    <details><summary>Recording details</summary>
      <p>{clip.origin === 'backfill' && 'Recovered · '}{clip.frames} frames · {clip.duration.toFixed(2)} s</p>
      <p>Epoch {clip.epoch}</p><p>SHA-256 {clip.sha}</p><p>Session {item.session_id}</p>
      <p>Crossing times use the recorder clock. Frame steps use the clip index.</p>
    </details>
  </section>
}

type DecisionProps = {
  item: Item; user: User; base: string; shift: string; busy: boolean
  blocked: boolean; save: (label: string, evidence: string) => void
}

function Decision({ item, user, base, shift, busy, blocked, save }: DecisionProps) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [label, select] = useState('')
  const [evidence, setEvidence] = useState('')
  const [image, setImage] = useState<'loading' | 'ready' | 'error'>('loading')
  const source = item.eligible ? base + '/review/frame' + query(shift) + '&session_id=' + encodeURIComponent(item.session_id)
    + '&track_id=' + item.track_id : evidencePath(base, shift, item, item.frame_index)
  const canEdit = item.eligible && user.permissions.includes('review')
  return <aside className="dr-decision" data-workspace-draft={label || evidence ? 'Review Studio (human decision)' : undefined}>
    <header><h2>Track {item.track_id}</h2>{item.revision > 0 && <span>Revision {item.revision}</span>}</header>
    <button className="dr-still" disabled={image !== 'ready'} onClick={() => dialog.current?.showModal()}
      title="Enlarge evidence" aria-label="Enlarge evidence">
      {image !== 'error' && <img src={source} alt={'Track ' + item.track_id + ' evidence'}
        onLoad={() => setImage('ready')} onError={() => setImage('error')}/>}
      {image !== 'ready' && <span>{image === 'loading' ? 'Checking evidence…' : 'Image unavailable'}</span>}
    </button>
    <dialog ref={dialog} aria-label="Enlarged evidence">
      <button onClick={() => dialog.current?.close()}>Close</button>
      {image === 'ready' && <img src={source} alt="Enlarged track evidence"/>}
    </dialog>
    {(!item.frame || !item.eligible) && <p className="dr-warn">No target box. Verify the vehicle in the clip.</p>}
    <dl>
      <dt>{item.manual ? 'Reviewed class' : 'Automatic class'}</dt>
      <dd className={finalClass(item) === 'UNKNOWN' ? 'dr-warn' : 'dr-accent'}>{finalClass(item)}</dd>
      {item.manual && item.manual !== item.automatic && <><dt>Automatic class</dt><dd>{item.automatic}</dd></>}
      {item.itc_class && <>
        <dt>Detector label</dt><dd>{item.native_label ?? 'Unresolved'}</dd>
        <dt>ITC estimate</dt><dd>{item.itc_auto ?? 'UNKNOWN'}</dd>
        <dt>ITC detail · draft</dt><dd className={item.itc_class === 'UNKNOWN' ? 'dr-warn' : 'dr-accent'}>{item.itc_class}</dd>
      </>}
      <dt>Supporting views</dt><dd>{item.support}</dd>
      {item.movements > 0 && <><dt>Movements</dt><dd>{item.movements}</dd></>}
    </dl>
    {!!item.conflict && <p className="dr-warn">Conflicting evidence. Check the clip before assigning a class.</p>}
    {item.review_hint && !item.manual && !item.conflict && item.automatic === 'UNKNOWN' &&
      <p><strong>VisDrone tracked a {item.review_hint.category}</strong> in {item.review_hint.views} views
        over {(item.review_hint.span_us / 1e6).toFixed(1)} s. Check the clip before choosing a survey class.</p>}
    {!item.review_hint && !item.manual && item.automatic === 'UNKNOWN' && item.tracking_type &&
      <p>Tracker saw <strong>{item.tracking_type}</strong> in {item.observed_frames} frames. Check the footage before assigning a class.</p>}
    {item.reason && <p>{item.reason.replaceAll('_', ' ')}</p>}
    {(item.uvh_evidence || item.itc_class) && <details className="dr-votes" key={identity(item)}>
      <summary>Classification evidence</summary>
      {item.itc_reason && <p>{item.itc_reason.replaceAll('_', ' ')}</p>}
      {item.itc_class && <p>{voteSummary(item.native_votes)}</p>}
      {item.uvh_evidence && <>
        <dl>
          <dt>Full frame / extra views</dt><dd>{item.uvh_evidence.primary} / {item.uvh_evidence.extra}</dd>
          <dt>Strong / weak matches</dt><dd>{item.uvh_evidence.strong} / {item.uvh_evidence.weak}</dd>
          <dt>No match / unmapped</dt><dd>{item.uvh_evidence.unmatched} / {item.uvh_evidence.unmapped}</dd>
          <dt>Vehicle family conflicts</dt><dd>{item.uvh_evidence.family_conflicts}</dd>
          <dt>Extra view conflicts</dt><dd>{item.uvh_evidence.supplemental_conflicts}</dd>
        </dl>
        <p>Conflicts can overlap with matches.</p>
      </>}
    </details>}
    {!!item.repeat_crossing && <p className="dr-warn">Repeat crossing. Check for a return trip or duplicate. Class edits keep all crossings.</p>}
    {canEdit ? <>
      <label htmlFor="review-label">Review as {user.reviewer}</label>
      <select id="review-label" disabled={busy || blocked} value={label} onChange={e => { select(e.target.value); setEvidence('') }}>
        <option value="">Choose a vehicle class</option>
        <optgroup label="ITC detail · draft">
          {detailCodes.map(c => <option key={c} value={c}>{c} · {classNames[c]}</option>)}
        </optgroup>
        <optgroup label="Legacy groups">
          {legacyCodes.map(c => <option key={c} value={c}>{c} · {classNames[c]}</option>)}
        </optgroup>
      </select>
      <p>{reviewGuidance(label)}</p>
      <label htmlFor="review-reference">Evidence reference {needsReference(label) ? '(required)' : '(optional)'}</label>
      <input id="review-reference" value={evidence} onChange={e => setEvidence(e.target.value)}
        required={needsReference(label)} disabled={busy || blocked} maxLength={160} placeholder="Field log or document ID"/>
      <button className="dr-save" id="review-save"
        disabled={!label || image !== 'ready' || busy || blocked || (needsReference(label) && !evidence.trim())}
        onClick={() => save(label, evidence.trim())}>Save decision</button>
      <p>Keep unclear vehicles unknown.</p>
    </> : <p>{item.eligible ? 'Read-only access' : 'Inspection only · no decision required'}</p>}
    {!!item.revisions.length && <details className="dr-history"><summary>Decision history ({item.revisions.length})</summary>
      {item.revisions.map(rev => <p key={rev.revision}><strong>#{rev.revision} · {rev.label}</strong> · {rev.reviewer}
        <br/>{local(rev.saved, true)}
        {rev.reviewer_evidence && <><br/>{rev.reviewer_evidence}</>}
      </p>)}
    </details>}
  </aside>
}

export default function DesktopReview({ permissions }: { permissions?: string[] } = {}) {
  const [user, identify] = useState<User>()
  const [cameras, list] = useState<Camera[]>([])
  const [camera, choose] = useState('')
  const [shifts, setShifts] = useState<Shift[]>([])
  const [shift, setShift] = useState('')
  const [page, show] = useState<Page>()
  const [offset, select] = useState(0)
  const [mode, filter] = useState('all')
  const [layers, updateLayers] = useState<LayerOptions>({
    boxes:true, ids:true, classes:true, focus:false, reviewed:false,
  })
  const [busy, setBusy] = useState(true)
  const [blocked, block] = useState(false)
  const [error, fail] = useState('')
  const [notice, notify] = useState('')
  const version = useRef(0)
  const locked = useRef(false)
  const [library, setLibrary] = useState<TestLibrary>({ entries: [], skipped: 0 })
  const [run, setRun] = useState('')
  const [hsr, setHsr] = useState(false)
  const [recount, setRecount] = useState(false)
  const studio = useRef<HTMLElement>(null)
  const simulation = library.entries.find(r => r.id === run)
  const field = sourcePath(run)
  const base = field + '/' + camera
  const selected = page?.items[offset]
  const currentUser = permissions && user ? { ...user, permissions } : user

  function canChangeMode() {
    return !studio.current?.querySelector('.tmc[data-workspace-draft],.tmc [data-workspace-draft],.dr-decision[data-workspace-draft]') ||
      window.confirm('Discard the unsaved layout or review changes for this shift?')
  }

  async function load(cid = '', sid = '', view = 'all', cursor = 0, retain?: string, source = run, initial = false) {
    if (locked.current) return
    if (recount && !canChangeMode()) return
    const id = ++version.current
    setBusy(true); fail(''); show(undefined); block(false); filter(view); select(0)
    if (!retain) notify('')
    try {
      if (!cid) {
        choose(''); list([]); setShift(''); setShifts([]); setRun(source); setHsr(false)
        const [operator, current, available] = await Promise.all([
          request<User>('/api/desktop/me'), request<Source>(sourcePath(source)),
          request<TestLibrary>(libraryPath).catch(() => null),
        ])
        if (version.current !== id) return
        if (available) setLibrary(available)
        if (!available || available.skipped) fail('Some test recordings are unavailable. Check the local test library.')
        let data = current
        if (initial && !source && current.configured === false && available?.entries.length) {
          source = available.entries[0]!.id
          setRun(source)
          data = await request<Source>(sourcePath(source))
          if (version.current !== id) return
        }
        identify(operator); list(data.cameras); setHsr(!!data.hsr_project)
        if (!data.cameras.length) {
          choose(''); setShifts([]); setShift('')
          if (!permissions || source) notify(data.message || 'No recordings available.')
          return
        }
        cid = source && run && data.cameras.some(c => c.camera_id === camera) ? camera : data.cameras[0]!.camera_id
      }
      choose(cid)
      if (!sid) {
        setShift(''); setShifts([])
        const options = (await request<{ items: Shift[] }>(sourcePath(source) + '/' + cid + '/shifts')).items
        if (version.current !== id) return
        setShifts(options)
        sid = options.find(s => !s.incomplete)?.shift_id ?? ''
        if (!sid) { notify(options.length ? 'Wait for analysis to finish, then refresh.' : 'No recorded shifts for this camera.'); return }
      }
      setShift(sid)
      const next = await request<Page>(sourcePath(source) + '/' + cid + '/studio' + query(sid) + '&filter=' + view + '&cursor=' + cursor)
      if (version.current !== id) return
      if (next.scope.camera_id !== cid || next.scope.shift_id !== sid) throw new Error('The selected recording changed.')
      show(next)
      if (retain) {
        const restored = next.items.findIndex(i => identity(i) === retain)
        // If a decision removes this track from the filter, stay at its place in the queue.
        select(restored >= 0 ? restored : Math.max(0, Math.min(offset, next.items.length - 1)))
      }
    } catch (e) {
      if (version.current === id) fail(errorText(e))
    } finally {
      if (version.current === id) setBusy(false)
    }
  }
  useEffect(() => {
    // Activity reconnects effects when the operator returns. Keep a loaded
    // page, track, unsaved decision and playback position. Retry an interrupted
    // read in its selected source instead of reverting to the default source.
    if (!page) void load(camera, shift, mode, 0, undefined, run, !camera && !run)
    return () => { version.current++ }
  }, [])

  async function save(label: string, evidence: string) {
    if (!selected || !page || !user || busy || locked.current || blocked || (needsReference(label) && !evidence.trim())) return
    locked.current = true
    setBusy(true); fail(''); notify('')
    try {
      const saved = await request<{ revision: number }>(base + '/review', {
        shift_id: shift, session_id: selected.session_id, track_id: selected.track_id,
        revision: selected.revision, label, reviewer: user.reviewer, reviewer_evidence: evidence || null,
      })
      locked.current = false
      notify('Track ' + selected.track_id + ' saved as ' + label + ' · Revision ' + saved.revision)
      await load(camera, shift, mode, page.cursor, identity(selected))
    } catch (e) {
      locked.current = false
      block(true); fail(errorText(e) + ' Refresh the shift before another decision.'); setBusy(false)
    }
  }

  return <main ref={studio} className="dr" data-workspace="review" aria-busy={busy}>
    <header className="dr-head">
      <h1>Review Studio</h1>
      {library.entries.length > 0 && <label className="dr-source">Source
        <select aria-label="Recording source" value={run} disabled={busy}
          onChange={e => { void load('', '', 'all', 0, undefined, e.target.value) }}>
          <option value="">Current workspace</option>
          <optgroup label="Latest comparison">
            {library.entries.filter(r => r.order < 100).map(r => <option key={r.id} value={r.id}>{r.name}</option>)}
          </optgroup>
          <optgroup label="Earlier simulations">
            {library.entries.filter(r => r.order >= 100).map(r =>
              <option key={r.id} value={r.id}>{local(r.saved, true)} · {r.name} · {r.id.slice(0, 6)}</option>)}
          </optgroup>
        </select>
      </label>}
      {simulation && <details className="dr-test">
        <summary>Simulation · edits stay in this copy</summary>
        <p>{simulation.tracks.toLocaleString()} tracks · {simulation.crossings.toLocaleString()} crossings · {simulation.unknown_crossings} initially unknown
          {simulation.fps != null && ' · ' + simulation.fps.toFixed(2) + ' worker FPS'}</p>
      </details>}
      {!run && hsr && currentUser && <TmcCampaign canExport={currentUser.permissions.includes('export')} disabled={busy}/>}
      {!permissions && user && <span>{user.name} · {user.role}</span>}
      {!busy && !cameras.length && (!permissions || !!run || !!error) && <button onClick={() => load()} aria-label="Refresh recordings"><Icon name="refresh" size={15}/>Refresh</button>}
      {permissions && <DesktopImports permissions={permissions} empty={!busy && !run && !cameras.length && !!user}
        simulation={!!simulation} onComplete={() => { if (!page && !busy && !run) void load() }}/>}
    </header>
    {cameras.length > 0 && <section className="dr-tools">
      <label>Camera<select id="review-camera" value={camera} disabled={busy} onChange={e => load(e.target.value)}>
        {cameras.map(c => <option key={c.camera_id} value={c.camera_id}>{c.name.startsWith(c.camera_id.slice(-2) + ' ') ? c.name : c.camera_id.slice(-2) + ' · ' + c.name}{c.scene ? ' · ' + c.scene.replaceAll('_', ' ') : ''}</option>)}
      </select></label>
      {shifts.length === 1 && <div className="dr-shift">Shift<span>{shiftTitle(shifts[0]!)}</span></div>}
      {shifts.length > 1 && <label>Shift<select id="review-shift" value={shift} disabled={busy}
        onChange={e => load(camera, e.target.value)}>
        {!shift && <option value="">No completed shift</option>}
        {shifts.map(s => <option key={s.shift_id} value={s.shift_id} disabled={!!s.incomplete}>
          {shiftTitle(s)}
        </option>)}
      </select></label>}
      <button disabled={busy} onClick={() => load(camera, shift, mode, page?.cursor)}><Icon name="refresh" size={15}/>Refresh</button>
      {currentUser && <button className="dr-recount" disabled={busy || !shift} aria-pressed={recount}
        title={shift ? 'Turning movement counts from saved observations' : 'Choose a completed shift first'}
        onClick={() => { if (canChangeMode()) setRecount(!recount) }}>
        {recount ? 'Back to track review' : 'Recount saved tracks'}</button>}
      {page && currentUser?.permissions.includes('export') && <div className="dr-downloads">
        <a href={base + '/package' + query(shift)} download>Export shift ZIP</a>
        {simulation?.hsr && <a href={field + '/hsr/package?media=false'} download>Draft HSR ZIP</a>}
      </div>}
    </section>}
    {error && <p className="dr-alert" role="alert">{error}</p>}
    {notice && <p className="dr-note" role="status">{notice}</p>}
    {busy && <p className="dr-note" role="status">Loading evidence…</p>}
    {!busy && recount && shift && currentUser && <DesktopTmc key={base + '/' + shift} base={base} shift={shift}
      permissions={currentUser.permissions} reviewer={currentUser.reviewer}/>}
    {!recount && page && page.scope.tracks > 0 && <section className="dr-summary" aria-label="Shift totals">
      <span><b>{page.scope.tracks}</b> tracks</span>
      <span><b>{page.scope.events}</b> crossings</span>
      <span className={page.unknown ? 'dr-warn' : undefined}><b>{page.unknown}</b> unknown tracks</span>
      <span className={page.unknown_crossings ? 'dr-warn' : undefined}><b>{page.unknown_crossings}</b> unknown crossings</span>
      {page.itc_pending != null && <span className={page.itc_pending ? 'dr-warn' : undefined}><b>{page.itc_pending}</b> need ITC review</span>}
      <span><b>{page.reviewed}</b> reviewed</span>
      {mode === 'unclassified_crossings' && !!Object.keys(page.unknown_crossings_by_tracker ?? {}).length &&
        <span title="Unknown crossings with consistent tracking labels. Survey classes still need review.">
          Tracker types · {Object.entries(page.unknown_crossings_by_tracker ?? {}).map(([type, n]) => type + ' ' + n).join(' · ')}
        </span>}
    </section>}
    {!recount && page && (page.scope.tracks === 0 ? <p className="dr-note">No tracks in this shift.</p> : <section className="dr-body">
      <aside className="dr-list">
        <select id="review-filter" value={mode} disabled={busy} aria-label="Track filter"
          onChange={e => load(camera, shift, e.target.value)}>
          {Object.entries(modes).map(([v, text]) => <option key={v} value={v}>{text}</option>)}
        </select>
        <div className="dr-rows">
          {page.items.map((item, i) => <button key={identity(item)} data-track-id={item.track_id}
            disabled={busy} onClick={() => select(i)} aria-pressed={offset === i}>
            <strong>#{item.track_id}</strong>
            <b className={finalClass(item) === 'UNKNOWN' ? 'dr-warn' : 'dr-accent'}>{finalClass(item)}</b>
            <small>{local(item.events[0]?.utc ?? item.started)} · {item.events.length
              ? item.events.length + (item.events.length === 1 ? ' crossing' : ' crossings') : 'Track only'}</small>
            {item.itc_class && <small>ITC · {item.itc_class}</small>}
            {item.tracking_type && !item.manual && <small>Tracker · {item.tracking_type}</small>}
            {!!item.conflict && <small className="dr-warn">Conflicting evidence</small>}
            {!!item.repeat_crossing && <small className="dr-warn">Repeat crossing</small>}
            {item.revision > 0 && <small>Reviewed</small>}
          </button>)}
        </div>
        {(page.cursor > 0 || page.next_cursor != null) && <div className="dr-pager">
          <button disabled={busy || !page.cursor} aria-label="Previous page" onClick={() => load(camera, shift, mode, page.cursor - 12)}>‹</button>
          <span>{page.cursor + 1}–{page.cursor + page.items.length} of {page.total}</span>
          <button disabled={busy || page.next_cursor == null} aria-label="Next page" onClick={() => load(camera, shift, mode, page.next_cursor!)}>›</button>
        </div>}
      </aside>
      {selected && currentUser ? <>
        <Player key={base + '/' + shift + '/' + identity(selected)} item={selected} base={base} shift={shift}
          options={layers} update={updateLayers}/>
        <Decision key={base + '/' + shift + '/decision/' + identity(selected) + '/' + selected.revision}
          item={selected} user={currentUser} base={base} shift={shift} busy={busy} blocked={blocked} save={save}/>
      </> : <p className="dr-no-matches">No tracks match this filter.</p>}
    </section>)}
  </main>
}
