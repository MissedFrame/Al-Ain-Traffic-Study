import { useEffect, useRef, useState } from 'react'
import { api, isImportedRecording, isUuid } from './prototypeApi'
import type { CohortTarget, FileRun } from './prototypeApi'
import { RecordingTrajectoryPlayer } from './RecordingTrajectoryPlayer'
import type { RecordingTrackJump } from './RecordingTrajectoryPlayer'
import './ReviewStudio.css'
import './StandaloneRecordingReview.css'

const pageSize = 100

function reviewable(run: FileRun) {
  return isImportedRecording(run.input_id) && run.retention !== null && run.drain_state === 'drained'
    && (run.state === 'completed' || run.state === 'stopped')
}

function trackNumber(value: string) {
  return /^[1-9][0-9]*$/.test(value) && Number.isSafeInteger(Number(value)) ? Number(value) : null
}

function ClipReview({ run, initialTrack }: { run: FileRun; initialTrack: string }) {
  const [entered, setEntered] = useState(initialTrack)
  const initialNumber = trackNumber(initialTrack)
  const [selection, setSelection] = useState(initialNumber ? { number: initialNumber, serial: 1 } : null)
  const [jump, setJump] = useState<RecordingTrackJump | null>(null)
  const [status, setStatus] = useState('')
  const index = useRef({ byNumber: new Map<number, CohortTarget>(), cursor: null as string | null, complete: false })

  useEffect(() => {
    if (!selection) return
    const { number, serial } = selection
    const controller = new AbortController()
    setStatus('Finding track ' + number + '…')
    async function find() {
      const saved = index.current
      while (!saved.byNumber.has(number) && !saved.complete) {
        const page = await api.cohort(run, saved.cursor, controller.signal, pageSize)
        if (controller.signal.aborted) return
        let previous = saved.cursor
        for (const { target } of page.items) {
          if (previous && target.track_id <= previous) throw new Error('Invalid track order')
          previous = target.track_id
        }
        if (page.next_cursor && (page.next_cursor !== previous || previous === saved.cursor)) throw new Error('Invalid track cursor')
        for (const { target } of page.items) {
          if (target.source_track_id !== null) saved.byNumber.set(target.source_track_id, target)
        }
        saved.cursor = page.next_cursor
        saved.complete = page.next_cursor === null
      }
      const target = saved.byNumber.get(number)
      setStatus(target ? '' : 'Track ' + number + ' was not saved for this recording.')
      if (target) setJump({ trackId: target.track_id, sourceTrackId: number, serial })
    }
    void find().catch(() => {
      if (!controller.signal.aborted) setStatus('The saved track list could not be loaded. Try again.')
    })
    return () => controller.abort()
  }, [run, selection])

  return <>
    <form className="recording-playback-page__controls" onSubmit={event => {
      event.preventDefault()
      const number = trackNumber(entered.trim())
      if (number === null) return
      setJump(null)
      setSelection(previous => ({ number, serial: (previous?.serial ?? 0) + 1 }))
    }}>
      <label htmlFor="recording-review-track">Track number</label>
      <input id="recording-review-track" inputMode="numeric" value={entered} onChange={e => setEntered(e.target.value)} />
      <button type="submit" disabled={trackNumber(entered.trim()) === null}>Show track in recording</button>
    </form>
    {status && <p role="status">{status}</p>}
    <RecordingTrajectoryPlayer run={run} jump={jump} focusedTrack={jump?.sourceTrackId ?? null} />
  </>
}

export function StandaloneRecordingReview() {
  const [params] = useState(() => new URLSearchParams(window.location.search))
  const [run, setRun] = useState<FileRun | null>(null)
  const [label, setLabel] = useState('')
  const [status, setStatus] = useState('Loading the saved recording…')

  useEffect(() => {
    document.title = 'Recording playback | Al Ain Traffic Study'
    const controller = new AbortController()
    const selected = params.get('run')
    if (selected && !isUuid(selected)) {
      setStatus('The recording link is invalid.')
      return
    }
    async function findRecording() {
      if (selected) {
        const run = await api.run(selected, controller.signal)
        return reviewable(run) ? run : null
      }
      const cursors = new Set<string>()
      let page = await api.runs(controller.signal)
      while (!controller.signal.aborted) {
        const recording = page.items.find(reviewable)
        if (recording || !page.next_cursor) return recording
        if (cursors.has(page.next_cursor)) throw new Error('Repeated recording cursor')
        cursors.add(page.next_cursor)
        page = await api.runs(controller.signal, page.next_cursor)
      }
    }
    void findRecording().then(recording => {
      if (controller.signal.aborted) return
      if (!recording) {
        setStatus('No completed saved recording is available.')
        return
      }
      setRun(recording)
      void api.catalog(controller.signal).then(catalog => {
        if (!controller.signal.aborted) setLabel(catalog.inputs.find(input => input.input_id === recording.input_id)?.label ?? '')
      }).catch(() => {})
    }).catch(() => {
      if (!controller.signal.aborted) setStatus('The saved recording could not be loaded.')
    })
    return () => controller.abort()
  }, [params])

  return <main className="review-studio recording-playback-page">
    <h1>Recording playback</h1>
    {label && <p>{label}</p>}
    {run ? <ClipReview key={run.run_id} run={run} initialTrack={params.get('track') ?? ''} /> : <p role="status">{status}</p>}
  </main>
}
