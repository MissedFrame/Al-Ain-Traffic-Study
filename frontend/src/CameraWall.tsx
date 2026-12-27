import { useEffect, useRef, useState } from 'react'
import type { CSSProperties } from 'react'
import { lag, parseFieldStatus, queueAge, recorderStates, sceneNames, size, time, workerStatus } from './FieldCameras'
import type { Camera, FieldStatus } from './FieldCameras'
import { acknowledge, age, emptyMonitor, layout, observe } from './fieldWallState'
import type { Incident, Monitor } from './fieldWallState'
import { Icon } from './ui/icons'
import './CameraWall.css'

type View = 'wall' | 'focus' | 'health'
const clock = (ms?: number) => ms ? time(new Date(ms).toISOString()) : '—'
const number = (c: Camera) => c.camera_id.slice(-2)
const shortcut = (c: Camera) => Number(number(c)) <= 10 ? String(Number(number(c)) % 10) : undefined
const name = (c: Camera) => c.name.replace(new RegExp('^' + number(c) + '\\s+'), '') || c.name
const total = (cameras: Camera[], count: (c: Camera) => number) => cameras.reduce((sum, c) => sum + count(c), 0)
const capture = (c: Camera, live: boolean) => live ? recorderStates[c.state] : 'Unknown'

function useMonitor() {
  const [state, setState] = useState(emptyMonitor)
  const failed = useRef(new Set<string>())
  useEffect(() => {
    let disposed = false
    let timer = 0
    const controller = new AbortController()
    async function poll() {
      let data: FieldStatus | undefined
      try {
        const r = await fetch('/api/field', { cache: 'no-store', mode: 'same-origin', redirect: 'error',
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(5000)]) })
        if (r.ok) data = parseFieldStatus(await r.json())
      } catch { /* Expire live access on all transport failures, including aborts and malformed JSON. */ }
      if (disposed) return
      const now = Date.now(), images = new Set(failed.current)
      setState(prev => observe(prev, data, now, images))
      timer = window.setTimeout(poll, 2000)
    }
    void poll()
    return () => { disposed = true; controller.abort(); window.clearTimeout(timer) }
  }, [])
  return {
    state, failed: failed.current,
    mark: (i: Incident) => setState(s => acknowledge(s, i.id, i.since, Date.now())),
  }
}

type Feed = { camera: Camera; state: Monitor; failed: Set<string> }

function Preview({ camera: c, state, failed }: Feed) {
  const [error, setError] = useState(false)
  const [received, setReceived] = useState<number>()
  const stale = (age(c.preview_at, state.checked ?? 0) ?? 0) >= 5
  const missing = !state.live ? 'Status unknown' : c.preview_configured === false
    ? 'No secondary stream' : stale ? 'Stale preview' : !c.preview ? c.state === 'stopped' ? 'Recorder idle' : 'Awaiting preview' : ''
  return <span className="cw-image">
    {!missing && <img alt={c.name} draggable={false} hidden={error} src={'/api/field/' + c.camera_id + '/preview?v=' + state.checked}
      onLoad={() => { setError(false); setReceived(Date.now()); failed.delete(c.camera_id) }}
      onError={() => { setError(true); failed.add(c.camera_id) }} />}
    {(missing || error) ? <span className="cw-missing"><Icon name="nocamera" size={22}/>{missing || 'Preview unavailable'}</span>
      : received && <time>{c.preview_at ? time(c.preview_at) : 'Received ' + clock(received)}</time>}
  </span>
}

function Tile({ camera: c, state, failed, selected, pick, focus, small }: Feed & {
  selected: boolean; pick(): void; focus(): void; small?: boolean
}) {
  const alert = state.live && state.incidents.find(a => a.camera === c.camera_id)
  return <button className="cw-tile" aria-pressed={selected} data-camera-id={c.camera_id} title={c.name + (small ? '' : ' · Double-click or press Enter to focus')} aria-keyshortcuts={shortcut(c)}
    onClick={pick} onDoubleClick={focus} onKeyDown={e => { if (e.key === 'Enter') { e.preventDefault(); focus() } }}
    aria-label={'Camera ' + number(c) + ', ' + name(c) + ', ' + capture(c, state.live)}>
    <Preview camera={c} state={state} failed={failed} />
    <b className="cw-num">{number(c)}</b>
    {!small && <>
      <span className="cw-badge" data-state={state.live ? c.state : 'unknown'}>
        {state.live && c.state === 'recording' && <i/>}{capture(c, state.live)}
      </span>
      <span className="cw-caption">
        <span>{name(c)}</span>
        {alert ? <small className={'cw-' + alert.severity}>{alert.title}</small> :
          <small>{state.live ? c.analysis.enabled ? c.analysis.pending + ' queued' : 'Analysis off' : 'Last known'}</small>}
      </span>
    </>}
  </button>
}

function Trend({ samples, span }: { samples: Monitor['samples']; span: number }) {
  const peak = Math.max(0, ...samples.map(p => p.queued))
  const max = Math.max(1, peak)
  const points = samples.map(({ queued }, i) => (i * 500 / Math.max(1, samples.length - 1)) + ',' + (86 - queued / max * 82))
  return <section className="cw-chart" style={{ gridColumn: 'span ' + span }}>
    <div><strong>Analysis queue</strong><span>{samples.length ? 'Peak ' + peak : 'Paused'}</span></div>
    <svg viewBox="0 0 500 90" preserveAspectRatio="none" aria-label="Queued clips over recent polls" role="img">
      <defs><linearGradient id="cw-fill" x1="0" x2="0" y1="0" y2="1">
        <stop stopColor="currentColor" stopOpacity=".25"/><stop offset="1" stopColor="currentColor" stopOpacity="0"/>
      </linearGradient></defs>
      <path d="M0 4H500M0 45H500M0 86H500" stroke="var(--ns-divider)" strokeDasharray="4 4"/>
      {samples.length === 1 && <circle cx="4" cy={peak ? 4 : 86} r="4" fill="currentColor"/>}
      {samples.length > 1 && <>
        <polygon points={'0,90 ' + points.join(' ') + ' 500,90'} fill="url(#cw-fill)"/>
        <polyline points={points.join(' ')} vectorEffect="non-scaling-stroke" fill="none" stroke="currentColor" strokeWidth="2"/>
      </>}
    </svg>
    <div><span>{clock(samples[0]?.at)}</span><span>{samples.length} {samples.length === 1 ? 'poll' : 'polls'}</span><span>{clock(samples.at(-1)?.at)}</span></div>
  </section>
}

function Inspector({ camera: c, state, view, goto, alerts }: Pick<Feed, 'camera' | 'state'> & {
  view: View; goto(v: View): void; alerts(): void
}) {
  const cameras = state.data!.cameras
  const recording = cameras.filter(c => c.state === 'recording').length
  const { analysis: a } = c
  const alertsHere = state.incidents.filter(i => i.camera === c.camera_id || !i.camera)
  const first = alertsHere[0]
  return <aside className="cw-inspector">
    <div className="cw-summary">
      <strong className="cw-label">{state.live ? 'Fleet status' : 'Last known totals'}</strong>
      <div>
        <a href="/?workspace=field" title="Open field controls">
          <b>{state.live ? recording + '/' + cameras.length : '—'}</b>Recording ›
        </a>
        {[
          [total(cameras, c => c.gaps), 'Capture gaps'],
          [total(cameras, c => c.segments), 'Sealed clips'],
          [total(cameras, c => c.analysis.pending), 'Queued clips'],
        ].map(([value, title]) => <span key={title}><b>{value}</b>{title}</span>)}</div>
    </div>
    <div className="cw-meta">
      <strong className="cw-label">Camera {number(c)} · {a.scene_profile ? sceneNames[a.scene_profile] : 'Standard'}</strong>
      <h2>{name(c)}</h2>
      <dl>{[
        ['Capture', capture(c, state.live)],
        ['Last main frame', time(c.last_frame_at)],
        ['Last clip start', time(c.last_segment_at)],
        ['Analysis', a.enabled ? workerStatus(a) ?? a.state : 'Off'],
        ...(a.pending ? [['Queued / oldest', a.pending + ' / ' + lag(queueAge(a))]] : []),
        ['Archive free', size(c.free_bytes)],
        ['At peak fleet rate', lag(c.archive_remaining_seconds)],
      ].map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
      {(a.enabled || a.pending > 0 || a.processing_fps != null) && <details className="cw-details">
        <summary>Analysis details</summary>
        <dl>{[
          ['Worker', a.worker_id ?? '—'],
          ...(!state.live || a.worker_pool_online == null ? [] : [
            ['Workers ready', a.worker_pool_online + ' / ' + a.worker_pool_size],
            ['Worker cameras', a.worker_camera_count ?? '—'],
            ['Worker avg FPS', a.worker_processing_fps?.toFixed(2) ?? '—'],
          ]),
          ['Last result delay', lag(a.result_delay_seconds)],
          ['Last clip FPS', a.processing_fps?.toFixed(2) ?? '—'],
        ].map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
      </details>}
      {first ? <button className={'cw-advice cw-' + first.severity} onClick={alerts}>
        <strong>{first.title} {alertsHere.length > 1 ? ' +' + (alertsHere.length - 1) : ''}</strong>
        <span>{first.detail}</span>
      </button> : a.worker_message && <p>{a.worker_message}</p>}
    </div>
    {view === 'wall' && <div className="cw-commands">
      <button className="cw-primary" onClick={() => goto('focus')} aria-keyshortcuts="Enter">
        <Icon name="review" size={16}/>Focus camera {number(c)}
      </button>
    </div>}
  </aside>
}

function FocusPlayer({ camera: c, state, failed }: Feed) {
  const newest = state.live && c.state === 'recording' ? c.latest_clip : null
  const [clip, setClip] = useState(newest)
  const [ended, setEnded] = useState(false)
  const [error, setError] = useState(false)
  const [preview, setPreview] = useState(false)
  useEffect(() => {
    if (!newest || preview) { setClip(null); return }
    if (!clip || (ended && newest.id !== clip.id)) {
      setClip(newest)
      setEnded(false)
      setError(false)
    }
  }, [newest, ended, clip, preview])
  const play = newest && clip && !preview
  return <section className="cw-player">
    <div className="cw-screen">
      {play && !error ? <video key={clip.id} autoPlay playsInline muted controls preload="auto"
        src={'/api/field/' + c.camera_id + '/focus/' + clip.id}
        onEnded={() => setEnded(true)} onPlay={e => {
          if (!e.currentTarget.getClientRects().length) e.currentTarget.pause()
          else setEnded(false)
        }}
        onError={() => { setError(true); setEnded(true) }}/> :
        <Preview camera={c} state={state} failed={failed} />}
    </div>
    <div className="cw-player-bar">
      <span>{play && !error ? <>Recorded clip (delayed) · {time(clip.started)} · {lag(clip.seconds)} {ended && ' · Waiting for next clip'}</>
        : !state.live ? 'Live status unavailable' : !newest && c.state !== 'recording' ? capture(c, true) : preview ? 'Secondary stream preview' : error
          ? 'Clip playback unavailable · Check codec and archive' : 'Preview only · Waiting for a sealed recording'}</span>
      {newest && <button onClick={() => setPreview(value => !value)}>{preview ? 'Show recording' : 'Show preview'}</button>}
    </div>
  </section>
}

function Health({ state, pick }: { state: Monitor; pick(c: Camera): void }) {
  return <section className="cw-health">
    <p>{!state.live && 'Last known values. '}Counts are provisional. Unknowns are unclassified tracks.</p>
    <div><table aria-label="Camera and analysis health">
      <thead><tr>{['Camera', 'Capture', 'Last frame', 'Gaps', 'Worker', 'Analysis', 'Queue', 'Oldest', 'FPS', 'Delay', 'Tracks', 'Unknown', 'Crossings']
        .map(h => <th key={h}>{h}</th>)}</tr></thead>
      <tbody>{state.data!.cameras.map(c => {
        const a = c.analysis
        return <tr key={c.camera_id}>
          <th><button onClick={() => pick(c)}>{number(c)} · {name(c)}</button></th>
          {[capture(c, state.live), time(c.last_frame_at), c.gaps, a.worker_id ?? '—', a.state, a.pending, lag(queueAge(a)),
            a.processing_fps?.toFixed(2) ?? '—', lag(a.result_delay_seconds), a.tracks, a.counts.UNKNOWN ?? '—',
            a.crossings ?? '—'].map((v, i) => <td key={i}>{v}</td>)}
        </tr>
      })}</tbody>
    </table></div>
    <details className="cw-details"><summary>How to read these measures</summary>
      <p>Queue age starts at the beginning of a clip. Delay runs from the end of a clip to its result.
        FPS covers the last processed clip per camera. Shared worker rates cannot be added.</p>
    </details>
  </section>
}

function Incidents({ state, mark, close, select }: {
  state: Monitor; mark(i: Incident): void; close(): void; select(camera: string): void
}) {
  const box = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    if (box.current && !box.current.open) box.current.showModal()
  }, [])
  return <dialog ref={box} aria-label="Alerts" className="cw-alerts" onClose={close}>
    <header><h2>Alerts · {state.incidents.length} open</h2><button onClick={close}>Close</button></header>
    <p>Session history only. Acknowledging an alert leaves the fault open.</p>
    {!state.incidents.length && <p>No open alerts.</p>}
    {[...state.incidents, ...state.history].map(i => <article key={i.id + '/' + i.since}>
      <div><strong className={i.cleared ? '' : 'cw-' + i.severity}>{i.title}</strong>
        {i.camera && <button onClick={() => select(i.camera)}>Camera {i.camera.slice(-2)}</button>}</div>
      <p>{i.detail}</p>
      <div>
        <span>Opened {clock(i.since)} {i.acknowledged && ' · Acknowledged ' + clock(i.acknowledged)}
          {i.cleared && ' · Cleared ' + clock(i.cleared)}</span>
        {!i.cleared && !i.acknowledged && <button onClick={() => mark(i)}>Acknowledge</button>}
      </div>
    </article>)}
  </dialog>
}

export function CameraWall({ desktop = false }: { desktop?: boolean } = {}) {
  const { state, failed, mark } = useMonitor()
  const [selected, select] = useState('')
  const [view, goto] = useState<View>('wall')
  const [alerts, showAlerts] = useState(false)
  const [compact, change] = useState(() => {
    try { return localStorage.getItem('field.compact') === 'yes' } catch { return false }
  })
  const cameras = state.data?.cameras ?? []
  const current = cameras.find(c => c.camera_id === selected) ?? cameras[0]
  const grid = layout(cameras.length, compact)
  const setup = state.data?.configured === false && !state.incidents.length
  const status = state.live ? 'Connected' : !state.checked ? 'Checking' : setup ? 'Setup required' : 'Contact lost'
  const unacknowledged = state.incidents.filter(i => !i.acknowledged).length
  useEffect(() => {
    function key(e: KeyboardEvent) {
      if (alerts || e.ctrlKey || e.altKey || e.metaKey || !(e.target instanceof Element)) return
      if (e.key === 'Escape' && !document.fullscreenElement) { goto('wall'); return }
      if (e.target.closest('select, input, video, textarea, dialog')) return
      if (!current) return
      if (/^[0-9]$/.test(e.key)) {
        const hit = cameras.find(c => shortcut(c) === e.key)
        if (hit) {
          select(hit.camera_id)
          if (document.activeElement instanceof HTMLElement) document.activeElement.blur()
          if (view === 'health') goto('wall')
        }
      }
      if (e.key === 'Enter' && view === 'wall' && !e.target.closest('button, a')) goto('focus')
    }
    document.addEventListener('keydown', key)
    return () => document.removeEventListener('keydown', key)
  }, [alerts, cameras, current, view])
  const toggle = () => {
    try { localStorage.setItem('field.compact', compact ? 'no' : 'yes') } catch { /* session only */ }
    change(!compact)
  }
  return <main className="cw" data-workspace={view} aria-busy={!state.checked}>
    <header className="cw-toolbar">
      {view !== 'wall' && <button onClick={() => goto('wall')} aria-keyshortcuts="Escape">← Back to wall</button>}
      <h1>{view === 'health' ? 'Fleet health' : view === 'focus' && current ? number(current) + ' · ' + name(current) : 'Camera wall'}</h1>
      {current && view !== 'focus' && <span>{cameras.length} {cameras.length === 1 ? 'camera' : 'cameras'}</span>}
      <div>
        <span role="status" className={state.live ? 'cw-good' : 'cw-warning'}>{status}</span>
        {state.live && <time title="Last update">{clock(state.confirmed)}</time>}
        {view === 'wall' && cameras.length > 6 &&
          <button onClick={toggle}>{compact ? 'Standard grid' : 'Compact grid'}</button>}
        {current && view !== 'health' &&
          <button onClick={() => goto('health')}><Icon name="results" size={16}/>Fleet health</button>}
        {!desktop && view === 'health' && <a href="/?workspace=field">Field controls</a>}
        {(state.incidents.length > 0 || state.history.length > 0) &&
          <button className={unacknowledged ? 'cw-warning' : ''} onClick={() => showAlerts(true)}>
            {state.incidents.length ? state.incidents.length + (state.incidents.length === 1 ? ' alert' : ' alerts') : 'Alert history'}
            {!!unacknowledged && <b>{unacknowledged === state.incidents.length ? 'New' : unacknowledged + ' new'}</b>}
          </button>}
      </div>
    </header>
    {state.checked && !state.live && !setup && <div className="cw-warning cw-banner" role="alert">
      {state.confirmed ? 'Status unknown. Last confirmed ' + clock(state.confirmed) + '. Values may be stale.'
        : state.data?.message || 'Waiting for the field recorder. Reconnecting automatically.'}
    </div>}
    {!current ? <div className="cw-empty">
      <Icon name="camera" size={42}/>
      <h2>{!state.checked ? 'Checking field recorder…' : setup ? 'No cameras configured' : 'Recorder unavailable'}</h2>
      {setup && <p>{desktop ? 'Create or open a project to set up cameras.' :
        state.data?.message || 'Configure the main and preview streams in cameras.json.'}</p>}
      {state.checked && (setup && desktop
        ? <a className="cw-primary" href="/?workspace=projects">Open Projects</a>
        : <a className="cw-primary" href="/?workspace=field">Open field controls</a>)}
    </div> : view === 'health' ? <Health state={state} pick={c => { select(c.camera_id); goto('focus') }}/> :
      <div className="cw-layout">
        <div className={view === 'focus' ? 'cw-focus' : 'cw-wall'}>
          {view === 'focus' && <FocusPlayer camera={current} key={current.camera_id + current.epoch}
            state={state} failed={failed}/>}
          <div className={view === 'focus' ? 'cw-strip' : 'cw-grid'} style={{
            '--cw-cols': grid.columns, '--cw-rows': grid.rows,
          } as CSSProperties}>
            {cameras.map(c => <Tile key={c.camera_id} camera={c} state={state} failed={failed}
              small={view === 'focus'} selected={current.camera_id === c.camera_id} pick={() => select(c.camera_id)}
              focus={() => { select(c.camera_id); goto('focus') }}/>)}
            {view === 'wall' && grid.spare > 0 && <Trend samples={state.samples} span={grid.spare}/>}
          </div>
        </div>
        <Inspector camera={current} view={view} state={state} goto={goto} alerts={() => showAlerts(true)}/>
      </div>}
    {alerts && <Incidents state={state} close={() => showAlerts(false)} mark={mark}
      select={id => { showAlerts(false); select(id); goto('wall') }}/>}
  </main>
}
