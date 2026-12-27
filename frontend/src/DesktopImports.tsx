import { useEffect, useRef, useState } from 'react'
import { canReturnHome, confirmWorkspaceSwitch } from './workspaceSwitch'
import './DesktopImports.css'

type Recording = {
  id: string; name: string; current: boolean; frames: number; width: number; height: number
  seconds: number; fps: number; created_utc: string; sha256: string
  analysis_mode?: string
}
type Library = {
  entries: Recording[]; skipped: number; can_open: boolean; automatic_available?: boolean; overhead_available?: boolean
}
type Status = { online: boolean; cameras: { analysis: {
  enabled: boolean; frames: number; pending: number; failed: number; processing_fps: number | null
  automatic_review?: { primary_seconds: number; review_seconds: number; before: number; after: number; unknown: number }
} }[] }
const api = '/api/desktop/imports'
type Line = [number, number, number, number]
const defaultLine: Line = [.03, .5, .97, .5]
const verticalLine: Line = [.5, .03, .5, .97]
const profiles: Record<string, string> = {
  standard: 'Automatic · Road traffic', dense: 'Automatic · Dense traffic',
  riders: 'Automatic · Fast riders / time-lapse', side: 'Automatic · Side view',
  overhead: 'Automatic · Overhead', aerial: 'Automatic · Overhead with line recovery',
  basic: 'Basic · First pass only',
}
const format = (r: Recording) => r.width + ' × ' + r.height + ' · ' + r.fps.toFixed(2) + ' FPS · ' + r.seconds.toFixed(1) + ' s · ' + profiles[r.analysis_mode || 'basic']
const describe = (e: unknown) => e instanceof Error ? e.message : 'Could not reach the recording library.'

async function request<T>(url: string, body?: File | object): Promise<T> {
  const file = body instanceof File
  const result = await fetch(url, {
    mode:'same-origin', cache:'no-store', redirect:'error',
    ...(body && { method:'POST', headers:{ 'Content-Type': file ? 'video/mp4' : 'application/json' },
      body: file ? body : JSON.stringify(body) }),
  })
  const data = await result.json()
  if (!result.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Check the selected recording.')
  return data
}

export default function DesktopImports({ permissions, onComplete, empty = false, simulation = false }: {
  permissions: string[]; onComplete: () => void; empty?: boolean; simulation?: boolean
}) {
  const [library, setLibrary] = useState<Library>()
  const [file, choose] = useState<File>()
  const [src, preview] = useState('')
  const [line, setLine] = useState(defaultLine)
  const [profile, setProfile] = useState<string>()
  const mode = library?.automatic_available ? profile || 'standard' : 'basic'
  const vertical = mode === 'side'
  const horizontal = ['dense', 'riders', 'aerial'].includes(mode)
  const resetLine = vertical ? verticalLine : defaultLine
  const [drawing, setDrawing] = useState<[] | [number, number]>()
  const [busy, wait] = useState('')
  const [error, fail] = useState('')
  const [notice, say] = useState('')
  const [status, setStatus] = useState<Status>()
  const dialog = useRef<HTMLDialogElement>(null)
  const input = useRef<HTMLInputElement>(null)
  const completed = useRef('')
  const current = simulation ? undefined : library?.entries.find(r => r.current)
  const canOperate = permissions.includes('operate')
  const analysis = status?.cameras[0]?.analysis
  const review = analysis?.automatic_review
  const ready = !!(analysis?.frames && !analysis.failed && !analysis.pending)
  const working = !!(status?.online && analysis?.enabled && !analysis.failed && !ready)
  const reload = useRef(onComplete)
  reload.current = onComplete

  useEffect(() => {
    let live = true
    request<Library>(api).then(data => { if (live) setLibrary(data) }).catch(e => { if (live) fail(describe(e)) })
    return () => { live = false }
  }, [])
  useEffect(() => {
    if (!file) { preview(''); return }
    const url = URL.createObjectURL(file)
    preview(url)
    return () => URL.revokeObjectURL(url)
  }, [file])
  useEffect(() => {
    if (!current) return
    let live = true
    let timer: ReturnType<typeof setTimeout>
    async function poll() {
      try {
        const data = await request<Status>('/api/field')
        if (!live) return
        setStatus(data)
        const a = data.cameras[0]?.analysis
        if (a?.frames && !a.pending && !a.failed && completed.current !== current!.id) {
          completed.current = current!.id
          reload.current()
        }
      } catch { if (live) setStatus(undefined) }
      finally { if (live) timer = setTimeout(poll, 2500) }
    }
    void poll()
    return () => { live = false; clearTimeout(timer) }
  }, [current?.id])

  async function task(message: string, run: () => Promise<void>) {
    if (busy) return
    wait(message); say(''); fail('')
    try { await run() } catch (e) { fail(describe(e)) } finally { wait('') }
  }
  const refresh = async () => setLibrary(await request<Library>(api))
  function select(next?: File) {
    choose(next); setProfile(undefined); setLine(defaultLine); setDrawing(undefined); fail(''); say('')
    if (!next && input.current) input.current.value = ''
  }
  async function save() {
    if (!file) return
    if (!file.name.toLowerCase().endsWith('.mp4') || !file.size || file.size > 2 * 1024 ** 3)
      throw new Error('Choose an MP4 file up to 2 GiB.')
    const query = new URLSearchParams({name:file.name, line:line.join(','), mode})
    const item = await request<Recording>(api + '?' + query, file)
    select()
    say(item.name + ' saved. Open the recording to analyze it.')
    await refresh()
  }
  const feedback = <>{error && <p className="dr-alert" role="alert">{error}</p>}
    {(busy || notice) && <p className="dr-note" role="status">{busy || notice}</p>}</>
  const inline = empty && !current && !simulation
  const draft = file ? 'Review Studio (video import)' : undefined
  const editor = <>
    {canOperate && <>
      <div className="di-top">
        <input ref={input} type="file" id="standalone-file" aria-label="Select MP4" accept=".mp4,video/mp4"
          disabled={!!busy} onChange={e => select(e.target.files?.[0])}/>
        {inline && file && <button disabled={!!busy} onClick={() => select()}>Cancel import</button>}
      </div>
      <p>H.264 MP4 · up to 2 GiB and 60,000 frames · saved as a local copy</p>
      {file && src && <>
        <div className="di-top">
          <label htmlFor="analysis-profile">Analysis</label>
          <select id="analysis-profile" value={mode} disabled={!!busy} onChange={e => {
            const next = e.target.value
            setProfile(next); setDrawing(undefined)
            if (next === 'side' && (line[0] !== line[2] || line[1] >= line[3])) setLine(verticalLine)
            if (['dense', 'riders', 'aerial'].includes(next) && (line[1] !== line[3] || line[0] >= line[2])) setLine(defaultLine)
          }}>
            {Object.entries(profiles).map(([key, name]) => {
              const overhead = key === 'aerial' || key === 'overhead'
              const available = overhead ? library?.overhead_available : library?.automatic_available
              return <option key={key} value={key} disabled={key !== 'basic' && !available}>{name}</option>
            })}
          </select>
        </div>
        <p>{!library?.automatic_available ? 'Automatic review models are unavailable on this installation.' :
          mode === 'basic' ? 'Use the first detector and tracker only.' :
          'Analyze video will also check wheels, body type, three-wheelers and missed or repeated crossings.'}
          {vertical ? ' Draw from top to bottom for left-to-right traffic.' : horizontal ? ' Draw from left to right.' : ''}
        </p>
        <div className="di-visual">
          <video controls muted playsInline src={src} aria-label="Source preview" onLoadedMetadata={e => { e.currentTarget.currentTime = .1 }}/>
          <svg viewBox="0 0 1 1" preserveAspectRatio="none" className={drawing ? 'draw' : ''}
            onClick={e => {
              if (!drawing) return
              const rect = e.currentTarget.getBoundingClientRect()
              const point: [number, number] = [
                +((e.clientX - rect.left)/rect.width).toFixed(5),
                +((e.clientY - rect.top)/rect.height).toFixed(5),
              ]
              if (!drawing.length) setDrawing(point)
              else {
                if (horizontal) point[1] = drawing[1]
                if (vertical) point[0] = drawing[0]
                if ((vertical && point[1] < drawing[1]) || (horizontal && point[0] < drawing[0]))
                  setLine([...point, ...drawing])
                else setLine([...drawing, ...point])
                setDrawing(undefined)
              }
            }}>
            <line x1={line[0]} y1={line[1]} x2={line[2]} y2={line[3]} stroke="#59ffe6" strokeWidth="3" vectorEffect="non-scaling-stroke"/>
            {drawing?.length === 2 && <circle cx={drawing[0]} cy={drawing[1]} r=".014" fill="yellow"/>}
          </svg>
        </div>
        <div className="di-top">
          <button disabled={!!busy} onClick={() => setDrawing(drawing ? undefined : [])}>{drawing ? 'Cancel drawing' : 'Draw counting line'}</button>
          {!drawing && line !== resetLine && <button disabled={!!busy} onClick={() => setLine(resetLine)}>Reset line</button>}
          {drawing && <span>Click the {drawing.length ? 'end' : 'start'} point.</span>}
          <button className="di-action" disabled={!!busy || !!drawing || !library} id="save-import"
            onClick={() => task('Copying and verifying video…', save)}>Save recording</button>
        </div>
      </>}
    </>}
    {feedback}
    {error && <button disabled={!!busy} onClick={() => task('Refreshing…', refresh)}>Refresh library</button>}
    {library && library.skipped > 0 && <p className="dr-alert">Some saved files could not be validated.</p>}
    {library && library.entries.length > 0 && canOperate && <h2>Saved videos</h2>}
    {library?.entries.length === 0 && !canOperate && <p>No saved videos yet.</p>}
    {library?.entries.map(r => <div className="di-row" key={r.id}>
      <div className="di-current"><strong>{r.name}</strong><span>{format(r)} · {new Date(r.created_utc).toLocaleString()} · {r.sha256.slice(0,10)}</span></div>
      {r.current ? <span>Current</span> : !library.can_open ? <span>Unavailable</span> :
      <button disabled={!!busy} onClick={() => task('Checking evidence…', async () => {
        if (!confirmWorkspaceSwitch()) return
        await request(api + '/' + r.id + '/open', {})
        say('Opening ' + r.name + ' in Review Studio…')
      })}>Open recording</button>}
    </div>)}
  </>
  return <>
    {!inline && <button id="import-library" onClick={() => {
      if (!dialog.current || dialog.current.open) return
      dialog.current.returnValue = ''
      dialog.current.showModal()
      void task('Reading library…', refresh)
    }}>{file ? 'Continue import' : canOperate && !library?.entries.length ? 'Import video' : 'Video library'}</button>}
    {canReturnHome() && <button disabled={!!busy} onClick={() => task('Returning to workspace…', async () => {
      if (confirmWorkspaceSwitch()) await request('/api/desktop/workspace/home', {})
    })}>Return to workspace</button>}
    {!!current && <div className="di-strip">
      <div className="di-current"><strong>{current.name}</strong><span>{format(current)} · Times relative to import</span>
        {ready && review && <span>Crossings {review.before} → {review.after} · {review.unknown} unidentified · First pass {review.primary_seconds.toFixed(1)} s · Review {review.review_seconds.toFixed(1)} s</span>}
      </div>
      <span role="status">{!status ? 'Checking analysis…' : ready ? 'Complete · ' + analysis?.frames + ' frames' :
        analysis?.failed ? 'Analysis failed. Check the worker in Field controls.' : working ? 'Analyzing ' + current.frames + ' frames…' :
        status.online ? 'Worker ready' : 'Offline recording'}</span>
      {canOperate && status && !ready && !working && <button className="di-action" id="analyze-import" disabled={!!busy}
        onClick={() => task('Starting analysis…', async () => {
          await request(api + '/analyze', {})
          setStatus(await request<Status>('/api/field'))
        })}>{analysis?.failed ? 'Retry analysis' : 'Analyze video'}</button>}
      {canOperate && status?.online && ready && <button disabled={!!busy}
        onClick={() => task('Stopping worker…', async () => {
          await request('/api/desktop/recorder/stop', {})
          setStatus(await request<Status>('/api/field'))
        })}>Stop idle worker</button>}
    </div>}
    {inline ? <div className="di-start"><section className="di-inline" aria-label="Video library" data-workspace-draft={draft}>
      <h2>{canOperate ? 'Import video' : 'Video library'}</h2>
      {editor}
    </section></div> : <>
      {!dialog.current?.open && feedback}
      <dialog className="di-dialog" ref={dialog} aria-label="Standalone recordings"
        data-workspace-draft={draft}
        onCancel={e => { if (busy) e.preventDefault() }} onClose={e => {
          // Changing pages closes native modal layers, but the selected MP4
          // and any partially drawn line belong to this workspace.
          if (e.currentTarget.open || e.currentTarget.returnValue === 'workspace-switch') return
          select()
        }}>
        <div className="di-top"><h2>Video library</h2><button disabled={!!busy} onClick={() => dialog.current?.close()}>Close</button></div>
        {editor}
      </dialog>
    </>}
  </>
}
