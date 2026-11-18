import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { getRegistryCameras } from './api'
import type { RegistryCamera } from './api'
import { createStudy, evaluateStudy, getStudy, getStudyPackageJob, importRecordingManifest, importSpeedObservations, listStudies, mergeStudies, metric, newStudy, parseStudy, readPendingPackageRequest, recordStudyFile, rehearseStudyRecovery, saveStudy, startStudyPackageJob, StudyApiError, studyFileUrl } from './studyApi'
import type { PendingPackageRequest, StudyDocument, StudyEvaluation, StudyPackage, StudyPackageJob } from './studyApi'
import './StudyPanel.css'

const pretty = (value: unknown) => JSON.stringify(value, null, 2)
function StudyPanel({ apiAvailable }: { apiAvailable: boolean }) {
  const [items, setItems] = useState<StudyDocument[]>([])
  const [cameras, setCameras] = useState<RegistryCamera[]>([])
  const [study, setStudy] = useState<StudyDocument | null>(null)
  const [draft, setDraft] = useState('')
  const [name, setName] = useState('')
  const [site, setSite] = useState('')
  const [zone, setZone] = useState('Asia/Dubai')
  const [evaluation, setEvaluation] = useState<StudyEvaluation | null>(null)
  const [manifest, setManifest] = useState<StudyPackage | null>(null)
  const [source, setSource] = useState('')
  const [origin, setOrigin] = useState('')
  const [duration, setDuration] = useState('60')
  const [manifestRef, setManifestRef] = useState('')
  const [traceRef, setTraceRef] = useState('')
  const [calibrationId, setCalibrationId] = useState('')
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [catalogError, setCatalogError] = useState<string | null>(null)
  const [cameraError, setCameraError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [uncertainWrite, setUncertainWrite] = useState<{ id: string; create: boolean; jobId?: string; jobRevision?: number } | null>(null)
  const [packageRetry, setPackageRetry] = useState<PendingPackageRequest | null>(null)
  const [packageJob, setPackageJob] = useState<StudyPackageJob | null>(null)
  const [packageJobId, setPackageJobId] = useState('')
  const [reviewed, setReviewed] = useState(false)
  const [recovery, setRecovery] = useState<Record<string, unknown> | null>(null)
  const pending = useRef(false)
  const mounted = useRef(true)
  const controller = useRef<AbortController | null>(null)
  const createId = useRef(crypto.randomUUID())
  const catalogGeneration = useRef(0)
  const dirty = Boolean(study && draft !== pretty(study))
  const uncertain = uncertainWrite !== null

  async function refreshCatalogs(signal: AbortSignal) {
    const generation = ++catalogGeneration.current
    const [catalog, registry] = await Promise.allSettled([listStudies(signal), getRegistryCameras(signal)])
    if (!mounted.current || signal.aborted || generation !== catalogGeneration.current) return
    if (catalog.status === 'fulfilled') {
      setItems((previous) => mergeStudies(previous, catalog.value.items)); setCatalogError(null)
    } else setCatalogError('Study list unavailable. Refresh to retry; existing drafts are retained.')
    if (registry.status === 'fulfilled') { setCameras(registry.value.items); setCameraError(null) }
    else setCameraError('Camera list unavailable. Refresh to retry; the current source selection is retained.')
  }

  useEffect(() => {
    mounted.current = true
    return () => { mounted.current = false; controller.current?.abort() }
  }, [])
  useEffect(() => {
    if (!apiAvailable) return
    const request = new AbortController()
    void refreshCatalogs(request.signal)
    return () => request.abort()
  }, [apiAvailable])

  const accept = (saved: StudyDocument) => {
    if (!saved || typeof saved.study_id !== 'string' || !Number.isInteger(saved.revision)) throw new Error('Saved study was not confirmed by the server.')
    parseStudy(pretty(saved), saved)
    setStudy(saved); setDraft(pretty(saved)); setEvaluation(null); setManifest(null); setRecovery(null); setCalibrationId('')
    setPackageJob(null); setPackageRetry(null)
    try {
      const raw = localStorage.getItem('alain.packageJob.' + saved.study_id)
      const request = readPendingPackageRequest(raw, saved.study_id)
      setPackageJobId(request?.job_id ?? (raw && /^[0-9a-f-]{36}$/.test(raw) ? raw : ''))
      if (request?.pending) { setUncertainWrite({ id: saved.study_id, create: false, jobId: request.job_id, jobRevision: request.expected_revision }); setReviewed(false) }
    } catch { setPackageJobId('') }
    setItems((previous) => mergeStudies(previous, [saved]))
  }
  async function run(label: string, mutation: boolean, action: (signal: AbortSignal) => Promise<void>,
    writeTarget: { id: string; create: boolean; jobId?: string; jobRevision?: number } = { id: study?.study_id ?? createId.current, create: false }) {
    if (pending.current || !apiAvailable || (mutation && uncertain)) return
    pending.current = true; setBusy(label); setError(null); setNotice(null)
    const request = new AbortController(); controller.current = request
    try { await action(request.signal) }
    catch (reason) {
      if (!mounted.current) return
      setError(reason instanceof Error ? reason.message : String(reason))
      if (mutation && !(reason instanceof StudyApiError && reason.status >= 400 && reason.status < 500)) {
        setUncertainWrite(writeTarget); setReviewed(false)
        setNotice('The write outcome is unknown. Reload the saved study, review it, then explicitly unlock further writes. Your draft is retained.')
      }
    } finally {
      pending.current = false
      if (mounted.current) setBusy(null)
      if (controller.current === request) controller.current = null
    }
  }
  function rememberPackageRequest(request: PendingPackageRequest) {
    try { localStorage.setItem('alain.packageJob.' + request.study_id, JSON.stringify(request)) } catch { /* Visible request ID still supports manual recovery. */ }
  }
  async function submitPackageRequest(request: PendingPackageRequest, signal: AbortSignal) {
    if (!study || study.study_id !== request.study_id) throw new Error('Select the original study before retrying its package request.')
    setPackageJobId(request.job_id); setPackageJob(null); setManifest(null)
    rememberPackageRequest({ ...request, pending: true })
    let result
    try { result = await startStudyPackageJob({ ...study, revision: request.expected_revision }, request.job_id, signal) }
    catch (reason) {
      if (reason instanceof StudyApiError && reason.status >= 400 && reason.status < 500) {
        rememberPackageRequest({ ...request, pending: false }); setPackageRetry(null)
      }
      throw reason
    }
    setPackageRetry(null)
    await watchPackageJob(request.study_id, request.job_id, signal, result.job)
  }
  async function watchPackageJob(studyId: string, jobId: string, signal: AbortSignal, initial?: StudyPackageJob) {
    let job = initial
    while (!signal.aborted && mounted.current) {
      try { job = job ?? (await getStudyPackageJob(studyId, jobId, signal)).job }
      catch (reason) {
        if (reason instanceof StudyApiError && reason.status === 404 && uncertainWrite?.id === studyId
          && uncertainWrite.jobId === jobId && uncertainWrite.jobRevision !== undefined) {
          setPackageRetry({ study_id: studyId, job_id: jobId, expected_revision: uncertainWrite.jobRevision, pending: true })
          setReviewed(true); setNotice('The pending package job was not found. Review this result and unlock writes, then retry the original request with the same job ID and original revision. No request is retried automatically.')
          return
        }
        throw reason
      }
      if (signal.aborted || !mounted.current) throw new DOMException('Package polling stopped', 'AbortError')
      if (job.study_id !== studyId || job.job_id !== jobId) throw new Error('Package job scope mismatch; result was not accepted.')
      setPackageJob(job)
      if (job.state === 'completed' || job.state === 'failed' || job.state === 'interrupted') {
        rememberPackageRequest({ study_id: studyId, job_id: jobId, expected_revision: job.revision, pending: false }); setPackageRetry(null)
        if (job.state === 'completed') {
          if (!job.manifest) throw new Error('Completed job did not provide a confirmed package manifest.')
          setManifest(job.manifest); setNotice(`Draft package completed for study revision ${job.revision}.`)
        } else { setManifest(null); setNotice(`Package job ${job.state}: ${job.error ?? 'No finished package is claimed.'} Review before starting another job.`) }
        if (uncertainWrite?.id === studyId && uncertainWrite.jobId === jobId) setReviewed(true)
        return
      }
      if (job.state !== 'queued' && job.state !== 'running') throw new Error('Unknown package job state; no completion is claimed.')
      await new Promise<void>((resolve) => {
        const finish = () => { clearTimeout(timer); signal.removeEventListener('abort', finish); resolve() }
        const timer = setTimeout(finish, 1500)
        signal.addEventListener('abort', finish, { once: true })
        if (signal.aborted) finish()
      })
      job = undefined
    }
    throw new DOMException('Package polling stopped; the requested server job may still be running.', 'AbortError')
  }
  function changeEvidence(text: string) { setDraft(text); setEvaluation(null); setManifest(null); setRecovery(null) }
  function editScope(key: 'camera_ids' | 'start' | 'end', value: string | string[] | null) {
    if (!study) return
    try { const document = parseStudy(draft, study); document.source_selection = { ...document.source_selection, [key]: value }; changeEvidence(pretty(document)) }
    catch { setError('Correct the advanced evidence document before editing its source selection.') }
  }
  async function create(event: FormEvent) {
    event.preventDefault()
    const target = createId.current
    await run('Creating draft', true, async (signal) => {
      const result = await createStudy(newStudy(name.trim(), site.trim(), zone.trim(), target), signal)
      if (!mounted.current) return
      accept(result.study); createId.current = crypto.randomUUID(); setNotice('Draft created. No camera or model was started.')
    }, { id: target, create: true })
  }
  const disabled = !apiAvailable || busy !== null
  let scope = study?.source_selection
  try { if (study) scope = parseStudy(draft, study).source_selection } catch { /* Preserve invalid input for correction. */ }
  const refMetrics = evaluation?.references.metrics as Record<string, unknown> | undefined
  let calibrationIds: string[] = []
  try {
    const calibrations = study ? parseStudy(draft, study).calibrations : null
    if (Array.isArray(calibrations)) calibrationIds = calibrations.filter((row) => row && typeof row.id === 'string').map((row) => row.id)
  } catch { /* Preserve incomplete draft input. */ }
  const packageId = typeof manifest?.package_id === 'string' ? manifest.package_id : null
  const files = manifest?.files
  const filenames = Array.isArray(files) ? files.map((file) => typeof file === 'string' ? file : (file as { name?: string; filename?: string }).name ?? (file as { filename?: string }).filename).filter((file): file is string => typeof file === 'string')
    : files && typeof files === 'object' ? Object.keys(files) : []

  return <section className="panel study-panel" aria-labelledby="study-title">
    <div className="panel-heading"><div><p className="eyebrow">Study preparation and evidence</p><h2 id="study-title">Study workbench</h2></div><strong className="study-draft">Draft · field acceptance blocked</strong></div>
    <p>Prepare a site pilot, inspect evidence and export reconciled study files. Generic detector labels do not establish LV/MV/HV/MC. A saved draft or test recording does not certify a 72-hour survey.</p>
    {!apiAvailable && <p role="status">Study controls are unavailable until the local API is reachable. Unsaved evidence remains in this view.</p>}
    {error && <p className="study-error" role="alert">{error}</p>}
    {catalogError && <p className="study-error" role="alert">{catalogError}</p>}
    {cameraError && <p className="study-error" role="alert">{cameraError}</p>}
    {notice && <p role="status">{notice}</p>}
    {busy && <p role="status">{busy}…</p>}
    <form className="study-form" onSubmit={(event) => void create(event)}>
      <label>Study name<input required maxLength={240} value={name} onChange={(e) => setName(e.target.value)} /></label>
      <label>Site name<input required maxLength={240} value={site} onChange={(e) => setSite(e.target.value)} /></label>
      <label>Site timezone<input required value={zone} onChange={(e) => setZone(e.target.value)} /></label>
      <button className="button button--secondary" disabled={disabled || uncertain || dirty} type="submit">Create study draft</button>
    </form>
    <div className="study-form">
      <button className="button button--secondary" disabled={disabled} type="button" onClick={() => void run('Refreshing studies and cameras', false, refreshCatalogs)}>Refresh studies and cameras</button>
      <label>Saved study<select disabled={disabled || dirty || uncertain} value={study?.study_id ?? ''} onChange={(event) => {
        const id = event.target.value
        if (id) void run('Loading study', false, async (signal) => { const result = await getStudy(id, signal); if (mounted.current) accept(result.study) })
      }}><option value="">Select a saved draft</option>{items.map((item) => <option key={item.study_id} value={item.study_id}>{item.name} · revision {item.revision}</option>)}</select></label>
      <button className="button button--secondary" disabled={disabled || !study && !uncertain} type="button" onClick={() => void run('Reloading saved study', false, async (signal) => {
        if (uncertainWrite?.jobId) { setNotice('Use Check or resume package job to inspect the exact pending job before unlocking writes.'); return }
        const target = uncertainWrite?.id ?? study?.study_id ?? createId.current
        try {
          const result = await getStudy(target, signal)
          if (result.study.study_id !== target) throw new Error('Server returned a different study; recovery remains locked.')
          if (mounted.current) {
            accept(result.study)
            if (uncertainWrite?.create && createId.current === target) createId.current = crypto.randomUUID()
            setReviewed(true); setNotice('The requested saved revision was reloaded. Unsaved edits were discarded. Review it before another write.')
          }
        } catch (reason) {
          if (mounted.current && reason instanceof StudyApiError && reason.status === 404 && uncertainWrite?.create) {
            setReviewed(true); setNotice('The pending study ID was not found in saved state. Review this result before unlocking. A create retry will retain that same ID to prevent duplicate creation.')
          } else throw reason
        }
      })}>Reload saved (discard edits)</button>
    </div>
    {uncertain && <div className="study-recovery"><p>A previous write has an unknown outcome. Further writes are locked. Recovery target: {uncertainWrite.id}</p><button className="button button--secondary" disabled={disabled || !reviewed} onClick={() => { setUncertainWrite(null); setReviewed(false); setNotice('You confirmed review of the requested study. No request was retried automatically.') }}>I reviewed saved state; unlock writes</button></div>}
    {study && <>
      <h3>{study.name} · revision {study.revision}</h3>
      <p>Evidence kind: {study.data_kind === 'synthetic' ? 'synthetic test; measurements are not field results' : 'declared real source; permission and independent field validation are still required'}.</p>
      <div className="study-form">
        <label>Report source camera<select disabled={disabled || uncertain} value={scope?.camera_ids[0] ?? ''} onChange={(e) => editScope('camera_ids', e.target.value ? [e.target.value] : [])}><option value="">No camera selected</option>{cameras.map((camera) => <option key={camera.id} value={camera.id}>{camera.name}</option>)}</select></label>
        <label>Source start (ISO timestamp with offset)<input disabled={disabled || uncertain} value={scope?.start ?? ''} placeholder="2026-11-11T00:00:00+04:00" onChange={(e) => editScope('start', e.target.value || null)} /></label>
        <label>Source end (exclusive, with offset)<input disabled={disabled || uncertain} value={scope?.end ?? ''} placeholder="2026-11-12T00:00:00+04:00" onChange={(e) => editScope('end', e.target.value || null)} /></label>
      </div>
      <p>The selected window includes its start and excludes its end. Passage and turning evidence use event timestamps. Speed selection follows each retained snapshot's declared time basis. Observation-timed snapshots use section-traversal completion; historical snapshots retain ingestion-time selection or no captured speed. Unknown observation times remain separate ingestion-scoped diagnostics; their counts are not observation-window denominators or coverage. Inspect the retained basis, diagnostic interval and scope in each package. Video timestamps support elapsed-speed calculations, but declared mappings do not establish physical camera UTC.</p>
      {(scope?.camera_ids.length ?? 0) > 1 && <p role="status">This report selects {scope!.camera_ids.length} cameras: {scope!.camera_ids.map((id) => cameras.find((camera) => camera.id === id)?.name ?? id).join('; ')}. Choosing a camera above replaces this multi-camera selection; advanced evidence retains the full list.</p>}
      <details><summary>Advanced study evidence: permissions, reviewed references and calibration</summary>
        <p>Record the reviewed protocol, permission references, physical-vehicle inventory, source-linked predictions and measured calibration. Leave unknown values empty. Approval fields are metadata; they do not grant recording permission or certify a study.</p>
        <label>Study evidence document<textarea spellCheck={false} disabled={disabled || uncertain} value={draft} onChange={(e) => changeEvidence(e.target.value)} /></label>
      </details>
      <details><summary>Derive speeds from a saved tracking trace</summary>
        <p>Add a distance reference and two measurement gates under calibration evidence first. This imports confirmed source-timed trajectories and derives passage samples. It does not infer metres from pixels or activate a live speed producer.</p>
        <form className="study-form" onSubmit={(event) => { event.preventDefault(); void run('Extracting source-timed speed samples', true, async (signal) => {
          const result = await importSpeedObservations(study, traceRef, calibrationId, signal)
          if (mounted.current) { accept(result.study); setNotice(`${result.imported_samples} speed samples imported. Evaluate to inspect speed statistics and exclusions; physical calibration remains unverified.`) }
        }) }}>
          <label>Saved tracking trace path<input required value={traceRef} onChange={(e) => setTraceRef(e.target.value)} placeholder="output/…/observations.jsonl" /></label>
          <label>Measurement calibration<select required value={calibrationIds.includes(calibrationId) ? calibrationId : ''} onChange={(e) => setCalibrationId(e.target.value)}><option value="">Choose a saved calibration</option>{calibrationIds.map((id) => <option key={id} value={id}>{id}</option>)}</select></label>
          <button className="button button--secondary" type="submit" disabled={disabled || dirty || uncertain || !calibrationIds.includes(calibrationId)}>Import trajectories and derive speeds</button>
        </form>
      </details>
      <details><summary>Import a segmented recorder run</summary>
        <p>Import a stopped recorder run produced by the local survey recorder. Every retained segment is checked again before it enters the study. Recording permission, source-clock mapping and field acceptance require separate review.</p>
        <form className="study-form" onSubmit={(event) => { event.preventDefault(); void run('Verifying recorder manifest', true, async (signal) => {
          const result = await importRecordingManifest(study, manifestRef, signal)
          if (mounted.current) { accept(result.study); setNotice(`${result.imported_segments} verified recording segments imported. Evaluate readiness to inspect gaps and the 72-hour requirement.`) }
        }) }}>
          <label>Recorder manifest path<input required value={manifestRef} onChange={(e) => setManifestRef(e.target.value)} placeholder="data/recordings/…/state.json" /></label>
          <button className="button button--secondary" type="submit" disabled={disabled || dirty || uncertain}>Verify and import recorder segments</button>
        </form>
      </details>
      <div className="button-row study-actions">
        <button className="button" disabled={disabled || uncertain || !dirty} onClick={() => {
          let document: StudyDocument
          try { document = parseStudy(draft, study) } catch (reason) { setError(String((reason as Error).message)); return }
          void run('Saving study evidence', true, async (signal) => { const result = await saveStudy(document, study.revision, signal); if (mounted.current) { accept(result.study); setNotice('Evidence saved as a new revision.') } })
        }}>Save study evidence</button>
        <button className="button button--secondary" disabled={disabled || dirty || uncertain} onClick={() => void run('Checking study evidence', false, async (signal) => { setEvaluation(null); const result = await evaluateStudy(study.study_id, signal); if (mounted.current) setEvaluation(result.evaluation) })}>Check readiness</button>
        <button className="button button--secondary" disabled={disabled || dirty || uncertain || packageRetry !== null} onClick={() => {
          if (pending.current || disabled || dirty || uncertain || packageRetry) return
          const jobId = crypto.randomUUID()
          const request = { study_id: study.study_id, job_id: jobId, expected_revision: study.revision, pending: true }
          void run('Building draft study package; recording and camera controls remain independent', true,
            (signal) => submitPackageRequest(request, signal), { id: study.study_id, create: false, jobId, jobRevision: study.revision })
        }}>Build draft Excel / CSV / PDF</button>
        <button className="button button--secondary" disabled={disabled || dirty || uncertain} onClick={() => void run('Rehearsing draft recovery', true, async (signal) => { const result = await rehearseStudyRecovery(study.study_id, signal); if (mounted.current) setRecovery(result.recovery) })}>Rehearse draft recovery</button>
      </div>
      {dirty && <p role="status">Unsaved changes. Save or explicitly reload before evaluation, recording or export.</p>}
      <details open={packageJobId ? true : undefined}><summary>Package job status and recovery</summary>
        <p>Large exports run as one local job. Closing this view stops polling; it does not claim the server job stopped. Reopen the saved study and check its job ID. Interrupted jobs require an explicit new request.</p>
        <div className="study-form"><label>Package job ID<input maxLength={36} value={packageJobId} disabled={disabled || uncertain} onChange={(e) => setPackageJobId(e.target.value)} /></label>
          <button className="button button--secondary" disabled={disabled || !packageJobId || dirty} onClick={() => {
            const targetId = uncertainWrite?.jobId ? uncertainWrite.id : study.study_id
            const jobId = uncertainWrite?.jobId ?? packageJobId
            void run('Checking package job', false, (signal) => { setManifest(null); return watchPackageJob(targetId, jobId, signal) })
          }}>Check or resume package job</button></div>
        {packageJob && <p role="status">Job {packageJob.job_id}: {packageJob.state} · source revision {packageJob.revision}{packageJob.error ? ` · ${packageJob.error}` : ''}</p>}
        {packageRetry && <div className="study-recovery"><p>Original request: {packageRetry.job_id}, study revision {packageRetry.expected_revision}. A retry reuses this exact identity; a stale revision is rejected.</p><button className="button button--secondary" disabled={disabled || dirty || uncertain} onClick={() => {
          const request = packageRetry
          void run('Retrying the original reviewed package request', true, (signal) => submitPackageRequest(request, signal),
            { id: request.study_id, create: false, jobId: request.job_id, jobRevision: request.expected_revision })
        }}>Retry original package request</button></div>}
      </details>
      {evaluation && <div className="study-results">
        <h3>Readiness results · draft</h3>
        <ol>{(evaluation.gates ?? []).map((gate, i) => <li key={gate.id}><strong>{i + 1}. {gate.id.replaceAll('_', ' ')}</strong><span>{gate.state.replaceAll('_', ' ')}{gate.reasons.length > 0 ? ` · ${gate.reasons.map((reason) => reason.replaceAll('_', ' ')).join('; ')}` : ''}</span></li>)}</ol>
        <p>Reference recall: {metric(refMetrics?.recall)} · precision: {metric(refMetrics?.precision)} · route accuracy: {metric(refMetrics?.route_accuracy)} · class accuracy: {metric(refMetrics?.class_accuracy)}. These metrics use only the declared reference inventory.</p>
        <h4>Outstanding requirements</h4><ul>{evaluation.blockers.map((blocker) => <li key={blocker}>{blocker.replaceAll('_', ' ')}</li>)}</ul>
        <details><summary>Inspect recording, speed and model evidence</summary><pre>{pretty({ pipeline: evaluation.pipeline, recording: evaluation.recording, speed: evaluation.speed, preflight: evaluation.preflight })}</pre></details>
      </div>}
      {recovery && <details open><summary>Draft recovery rehearsal result</summary><p>This checks local draft reload and integrity. It does not establish recording recovery or full-host recovery.</p><pre>{pretty(recovery)}</pre></details>}
      <details className="study-recording"><summary>Test recording from an existing video file</summary>
        <p>Creates finite local test segments (up to 300 seconds), probes them and records coverage evidence. This does not open the USB camera, start live recording, establish training rights or replace a continuous field survey.</p>
        <form className="study-form" onSubmit={(event) => { event.preventDefault(); void run('Creating and probing test segments', true, async (signal) => {
          const result = await recordStudyFile(study, source, origin, Number(duration), signal)
          if (mounted.current) { accept(result.study); setNotice('Test recording segments created and probed. Evaluate readiness to inspect coverage and gaps.') }
        }) }}>
          <label>Provided test video<select value={['output/vision/youtube-goeU8KsBkcE/sample.mp4', 'output/vision/youtube-7LrWGGJFEJo/sample.mp4'].includes(source) ? source : ''} onChange={(e) => { if (e.target.value) setSource(e.target.value) }}><option value="">Select a provided clip or enter a project path</option><option value="output/vision/youtube-goeU8KsBkcE/sample.mp4">Provided YouTube Short</option><option value="output/vision/youtube-7LrWGGJFEJo/sample.mp4">Provided longer traffic clip</option></select></label>
          <label>Existing project video path<input required value={source} onChange={(e) => setSource(e.target.value)} placeholder="output/vision/…/sample.mp4" /></label>
          <label>Declared test start (with offset)<input required value={origin} onChange={(e) => setOrigin(e.target.value)} placeholder="2026-11-11T08:00:00+04:00" /></label>
          <label>Maximum seconds<input required type="number" min="1" max="300" value={duration} onChange={(e) => setDuration(e.target.value)} /></label>
          <button className="button button--secondary" disabled={disabled || dirty || uncertain} type="submit">Create test recording segments</button>
        </form>
      </details>
      {manifest && <div className="study-downloads"><h3>Draft study package</h3><p>Source study revision {String(manifest.revision ?? 'unknown')}; current draft revision {study.revision}. Unvalidated outputs retain missing-data and generic-class warnings.</p>{packageId && filenames.length > 0 ? <ul>{filenames.map((filename) => <li key={filename}><a href={studyFileUrl(study.study_id, packageId, filename)}>{filename}</a></li>)}</ul> : <pre>{pretty(manifest)}</pre>}</div>}
    </>}
  </section>
}
export { StudyPanel }
