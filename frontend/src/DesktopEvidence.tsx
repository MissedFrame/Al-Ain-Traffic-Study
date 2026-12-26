import { useEffect, useImperativeHandle, useLayoutEffect, useMemo, useRef, useState, type ReactNode, type Ref } from 'react'
import { Icon } from './ui/icons'
import { classNames as vehicleNames, codes, frameAtPosition, locateTrack, palette, paintOverlay, presentedFrame, readOverlay, savedIndex,
  type LayerOptions, type Overlay, type OverlayClip } from './desktopOverlay'

type Media = OverlayClip & { duration: number }
type Props = {
  clip: Media; session: string; selected: number
  videoUrl: string; overlayUrl: string; stillUrl: (index: number) => string
  cue: { seconds: number; frame?: number }
  options: LayerOptions; update: (next: LayerOptions) => void
  previous?: () => void; next?: () => void
  rate: number; setRate: (rate: number) => void
  annotation?: (aspect: number) => ReactNode
  sessionOffsetUs?: number
  frameClock?: Ref<() => number | null>
}
const stamp = (seconds: number) => Math.floor(seconds / 60) + ':' +
  (Math.floor(seconds) % 60).toString().padStart(2,'0') + '.' + Math.floor(seconds*10 % 10)

/** Mounted per sealed clip so a late media event cannot affect its replacement. */
export default function DesktopEvidence({ clip, session, selected, videoUrl, overlayUrl, stillUrl, cue,
  options, update, previous, next, rate, setRate, annotation, sessionOffsetUs, frameClock }: Props) {
  const video = useRef<HTMLVideoElement>(null)
  const still = useRef<HTMLImageElement>(null)
  const canvas = useRef<HTMLCanvasElement>(null)
  const frameText = useRef<HTMLSpanElement>(null)
  const paint = useRef<() => void>(() => {})
  const navigated = useRef(false)
  const appliedCue = useRef<Props['cue'] | null>(null)
  const presented = useRef<number | null>(null)
  const exact = useRef(-1)
  const [data, setData] = useState<Overlay>()
  const [overlayError, setOverlayError] = useState(false)
  const [retry, setRetry] = useState(0)
  const [index, step] = useState<number | undefined>(cue.frame)
  const [ready, setReady] = useState(false)
  const [playing, setPlaying] = useState(false)
  const [error, fail] = useState(false)
  const [frameError, failFrame] = useState(false)
  const [position, setPosition] = useState(cue.seconds)
  const [notice, setNotice] = useState('')
  const [aspect, setAspect] = useState(0)
  const supported = typeof HTMLVideoElement.prototype.requestVideoFrameCallback === 'function'
  const saved = data?.mode === 'sparse' ? savedIndex(data,selected) : null
  const location = useMemo(() => data ? locateTrack(data,selected) : null, [data,selected])
  const hasBoxes = useMemo(() => {
    if (data) for (const boxes of data.frames.values()) if (boxes.length) return true
    return false
  }, [data])
  const hasDecisions = useMemo(() => {
    if (data) for (const track of data.tracks.values()) if (track.manual !== null) return true
    return false
  }, [data])
  const visibleCodes = useMemo(() => {
    if (!data) return []
    const present = new Set(Array.from(data.tracks.values(), t =>
      options.itc ? t.itc_class ?? 'UNKNOWN' : options.reviewed ? t.manual ?? t.automatic : t.automatic))
    return codes.filter(code => present.has(code))
  }, [data, options.itc, options.reviewed])
  const hasDetail = useMemo(() => {
    if (data) for (const track of data.tracks.values()) if (track.itc_class !== undefined) return true
    return false
  }, [data])
  const pts = data?.pts_us
  const startUs = pts?.[0] ?? 0
  const mediaStart = startUs / 1e6
  const last = clip.frames - 1
  const frameTime = (i: number) => pts?.[i] != null ? (pts[i]! - startUs) / 1e6 : i * clip.duration / clip.frames
  const duration = Math.max(clip.duration,frameTime(last))
  // Only a decoded, stepped frame with a source timestamp may seed a correction.
  useImperativeHandle(frameClock,() => () => {
    if (index==null || sessionOffsetUs==null || pts?.[index]==null || frameError ||
      exact.current!==index || !still.current?.complete || !still.current.naturalWidth) return null
    return sessionOffsetUs + pts[index]! - startUs
  },[index,sessionOffsetUs,pts,startUs,frameError])

  useEffect(() => {
    const controller = new AbortController()
    const timer = window.setTimeout(() => controller.abort(),95000)
    let active = true
    setOverlayError(false)
    void readOverlay(overlayUrl,clip,session,controller.signal).then(result => {
      if (active && !controller.signal.aborted) setData(result)
    }).catch(() => {
      if (active) setOverlayError(true)
    }).finally(() => window.clearTimeout(timer))
    return () => { active = false; controller.abort(); window.clearTimeout(timer) }
  },[overlayUrl,session,retry])

  // Update canvas pixels directly in the presentation callback. The native
  // seek bar clock is suitable for navigation but cannot identify a frame.
  useLayoutEffect(() => {
    paint.current = () => {
      const node = video.current, image = still.current, layer = canvas.current
      if (!node || !layer) return
      const stepped = index != null
      const time = presented.current
      const visible = stepped
        ? image?.complete && image.naturalWidth && !frameError ? index : -1
        : !node.seeking && !error && time != null && data ? presentedFrame(data.pts_us,time) : -1
      exact.current = visible
      const mode = stepped ? 'step' : node.paused ? 'paused' : 'playing'
      paintOverlay(layer,stepped ? image?.naturalWidth ?? 0 : node.videoWidth,
        stepped ? image?.naturalHeight ?? 0 : node.videoHeight,data,visible,mode,selected,options)
      if (frameText.current) frameText.current.textContent = visible >= 0
        ? 'Frame ' + (visible+1) + ' / ' + clip.frames : ''
    }
    paint.current()
  },[data,index,options,selected,playing,frameError,error,clip.frames])

  useLayoutEffect(() => {
    const v = video.current!, layer = canvas.current!
    let disposed = false, generation = 0, callback: number | undefined
    let duringSeek: number | null = null
    const schedule = () => {
      if (!supported || disposed) return
      const token = generation
      callback = v.requestVideoFrameCallback((_now,info) => {
        if (disposed || token !== generation) return
        callback = undefined
        if (v.seeking) duringSeek = info.mediaTime
        else { presented.current = info.mediaTime; paint.current() }
        schedule()
      })
    }
    const cancel = () => {
      generation++
      if (callback != null) v.cancelVideoFrameCallback(callback)
      callback = undefined
    }
    const seeking = () => {
      cancel()
      presented.current = duringSeek = null
      paint.current()
      schedule()
    }
    const seeked = () => {
      if (duringSeek != null) { presented.current = duringSeek; duringSeek = null }
      paint.current()
    }
    const resize = new ResizeObserver(() => paint.current())
    resize.observe(layer)
    v.addEventListener('seeking',seeking)
    v.addEventListener('seeked',seeked)
    schedule()
    return () => {
      disposed = true
      v.pause()
      cancel()
      resize.disconnect()
      v.removeEventListener('seeking',seeking)
      v.removeEventListener('seeked',seeked)
    }
  },[supported])

  function seek(seconds: number) {
    const v = video.current
    if (!v) return
    step(undefined)
    failFrame(false)
    setNotice('')
    const time = Math.max(0, Math.min(seconds,frameTime(last)))
    setPosition(time)
    if (v.currentTime !== time + mediaStart) {
      presented.current = null
      v.currentTime = time + mediaStart
      paint.current()
    }
  }
  function showFrame(frame: number) {
    navigated.current = true
    video.current?.pause()
    failFrame(false)
    step(Math.max(0,Math.min(last,frame)))
  }
  useLayoutEffect(() => {
    const v = video.current
    // Reconnecting this workspace reuses the paused media element. Only a
    // new cue should move it away from the frame selected by the operator.
    if (!v || appliedCue.current === cue) return
    appliedCue.current = cue
    v.pause()
    navigated.current = false
    if (cue.frame != null) showFrame(cue.frame)
    else if (v.readyState >= 1) seek(cue.seconds)
  },[cue])
  // The metadata event can win the race with the annotation request. Move the
  // initial cue onto the media clock once, leaving user-initiated playback alone.
  useLayoutEffect(() => {
    const v = video.current
    if (mediaStart && v?.paused && v.readyState >= 1 && index == null && cue.frame == null
        && !navigated.current) seek(cue.seconds)
  },[mediaStart])

  function move(by: number) {
    const v = video.current
    if (!v || !ready) return
    const current = index ?? (exact.current >= 0 ? exact.current
      : pts?.length ? frameAtPosition(pts,v.currentTime) : Math.floor((v.currentTime - mediaStart) * clip.frames / duration))
    showFrame(Math.max(0,Math.min(last,current)) + by)
  }
  function togglePlayback() {
    const v = video.current
    if (!v || !ready) return
    navigated.current = true
    if (!v.paused) { v.pause(); return }
    if (index != null) seek(frameTime(index))
    setNotice('')
    void v.play().catch(() => setNotice('Unable to start playback. Try Play again.'))
  }
  function fullscreen() {
    const host = canvas.current?.closest<HTMLElement>('.dr-cinema')
    if (!host) return
    const action = document.fullscreenElement === host ? document.exitFullscreen() : host.requestFullscreen()
    void action.catch(() => setNotice('Fullscreen is unavailable in this window.'))
  }
  function toggle(field: keyof LayerOptions, text: string, name: string) {
    return <button aria-label={name} title={name} aria-pressed={options[field]}
      onClick={() => update({ ...options, [field]:!options[field] })}>{text}</button>
  }
  const source = !data ? 'Loading tracks…' : !hasBoxes ? 'No saved boxes'
    : data.mode === 'sparse' ? 'Saved frames only'
    : data.source === 'replayed' ? 'Full replay' : 'Recorded tracks'
  const current = index != null ? frameTime(index) : position
  return <>
    <div className="dr-layers" role="group" aria-label="Track overlays">
      {overlayError
        ? <button className="dr-warn" onClick={() => setRetry(retry+1)}>Retry overlays</button>
        : <span className={hasBoxes && data?.mode === 'full' ? 'dr-accent' : 'dr-warn'}>{source}</span>}
      {location != null && <button aria-label="Locate selected track" title={'Show a confirmed frame for track ' + selected}
        onClick={() => showFrame(location)}>Find #{selected}</button>}
      {hasBoxes && options.classes && <div className="dr-key" aria-label="Vehicle classes" role="list">
        {visibleCodes.map(code => <span key={code} role="listitem" title={vehicleNames[code]} style={{color:palette[code]}}>
          {code === 'UNKNOWN' ? '? Unknown' : code + ' ' + vehicleNames[code].replace(' vehicle','').toLowerCase()}
        </span>)}
      </div>}
      {hasBoxes && <>
        <div className="dr-switches">{toggle('focus','Selected only','Selected only')}</div>
        <details className="dr-overlays">
          <summary>{options.boxes || options.ids || options.classes ? 'Overlays' : 'Overlays off'}</summary>
          <div className="dr-switches">
            {toggle('boxes','Boxes','Boxes')}
            {toggle('ids','IDs','Track IDs')}
            {toggle('classes','Classes','Vehicle classes')}
          </div>
        </details>
      </>}
      {hasBoxes && (hasDecisions || hasDetail) && <select aria-label="Class source" value={options.itc ? 'itc' : options.reviewed ? 'reviewed' : 'automatic'}
        title="Reviewed uses the latest human decision where available"
        onChange={e => update({ ...options, reviewed:e.target.value === 'reviewed', itc:e.target.value === 'itc' })}>
        <option value="automatic">Automatic</option>
        {(hasDecisions || options.reviewed) && <option value="reviewed">Reviewed</option>}
        {(hasDetail || options.itc) && <option value="itc">ITC detail · draft</option>}
      </select>}
    </div>
    <div className="dr-screen">
      <video ref={video} muted playsInline aria-label="Recorded evidence" disablePictureInPicture
        hidden={index != null || error} src={videoUrl} onClick={togglePlayback}
        onLoadedMetadata={e => {
          if (annotation && e.currentTarget.videoHeight) setAspect(e.currentTarget.videoWidth / e.currentTarget.videoHeight)
          if (cue.frame == null) seek(cue.seconds)
          e.currentTarget.playbackRate = rate
        }}
        onLoadedData={() => setReady(true)} onError={() => fail(true)}
        onPlay={() => setPlaying(true)} onPause={() => setPlaying(false)}
        onTimeUpdate={e => setPosition(Math.max(0,e.currentTarget.currentTime - mediaStart))}/>
      {index != null && !frameError && <img ref={still} key={index} src={stillUrl(index)}
        alt={'Decoded frame ' + (index+1)} onLoad={e => {
          if (annotation && e.currentTarget.naturalHeight) setAspect(e.currentTarget.naturalWidth / e.currentTarget.naturalHeight)
          paint.current()
        }} onError={() => failFrame(true)}/>}
      <canvas ref={canvas} className="dr-track-canvas" aria-hidden="true"/>
      {aspect > 0 && !(index == null ? error : frameError) && annotation?.(aspect)}
      {(error && index == null || index != null && frameError) && <p role="alert">
        Evidence unavailable. Verify the archive and recording format, then refresh the shift.</p>}
    </div>
    <div className="dr-seek">
      <button className="dr-play" disabled={!ready || error} onClick={togglePlayback} aria-label={playing ? 'Pause' : 'Play'}>
        {playing ? <svg width="15" height="15" viewBox="0 0 16 16" fill="currentColor"><path d="M3 2h4v12H3zM10 2h4v12h-4z"/></svg>
          : <Icon name="play" size={16}/>}
      </button>
      <input type="range" aria-label="Seek recording" min={0} max={duration} step="any"
        disabled={!ready || error} value={Math.min(current,duration)} onChange={e => { navigated.current = true; seek(Number(e.target.value)) }}/>
      <span>{stamp(current)} / {stamp(duration)}</span>
      <span ref={frameText} className="dr-frame-number"/>
      <button type="button" aria-label="Toggle fullscreen" onClick={fullscreen} title="Toggle fullscreen">
        <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" strokeWidth="1.7">
          <path d="M2 6V2h4M10 2h4v4M14 10v4h-4M6 14H2v-4"/></svg>
      </button>
    </div>
    <div className="dr-controls">
      {previous && <button onClick={previous} aria-label="Previous clip">‹ Clip</button>}
      {next && <button onClick={next} aria-label="Next clip">Clip ›</button>}
      <button disabled={!ready || error || index === 0} onClick={() => move(-1)} aria-label="Previous frame">−1 frame</button>
      <button disabled={!ready || error || index === last} onClick={() => move(1)} aria-label="Next frame">+1 frame</button>
      {sessionOffsetUs != null && index != null && pts?.[index] != null && !frameError &&
        <small title="Clip start plus elapsed time on the clip timeline">Session ≈ {sessionOffsetUs+pts[index]!-startUs} µs</small>}
      {index != null ? <button className="dr-accent" onClick={() => seek(frameTime(index))}>Back to video</button>
        : saved != null && saved !== location && <button className="dr-accent" onClick={() => showFrame(saved)}>Saved frame</button>}
      <select value={rate} aria-label="Playback speed" onChange={e => {
        const newRate = Number(e.target.value)
        if (video.current) video.current.playbackRate = newRate
        setRate(newRate)
      }}>{[.25,.5,1,1.5,2].map(n => <option key={n} value={n}>{n}×</option>)}</select>
    </div>
    {(notice || overlayError || hasBoxes && (!supported || !pts?.length)) &&
      <p className="dr-warn" role="status">{notice || (overlayError
        ? 'Overlays unavailable. Original video remains playable.'
        : 'Track timing unavailable. Use frame steps for saved positions.')}</p>}
  </>
}
