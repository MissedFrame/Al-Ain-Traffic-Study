import { useEffect, useRef, useState } from 'react'
import type HlsPlayer from 'hls.js'
import type { CameraSnapshot } from './api'
import { StatusIcon } from './ui/icons'
import type { StatusState } from './ui/icons'

export type PlaybackState =
  | 'off'
  | 'stopped'
  | 'waiting'
  | 'connecting'
  | 'live'
  | 'stale'
  | 'reconnecting'
  | 'paused'
  | 'hidden'
  | 'unknown'
  | 'unsupported'
  | 'error'

type StreamStatus = { hls_url: string; ready: boolean }

type Props = {
  camera: CameraSnapshot | null
  stream: StreamStatus | null
  apiAvailable: boolean
  onPlaybackState?: (state: PlaybackState) => void
  onPlaybackFpsChange?: (fps: number | null) => void
}

const defaultStreamUrl = 'http://127.0.0.1:8888/alain-camera-01/index.m3u8'
const staleAfterMs = 6_000
const startupTimeoutMs = 12_000
const maxReconnects = 5
const retryBaseMs = 750
const retryMaxMs = 12_000

const playbackStatus: Record<PlaybackState, StatusState> = {
  off: 'off', stopped: 'off', paused: 'off', hidden: 'off',
  waiting: 'warning', connecting: 'warning', stale: 'warning', reconnecting: 'warning',
  live: 'ok',
  unknown: 'critical', unsupported: 'critical', error: 'critical',
}

export function LiveCameraPlayer({ camera, stream, apiAvailable, onPlaybackState, onPlaybackFpsChange }: Props) {
  const videoRef = useRef<HTMLVideoElement>(null)
  const retryCountRef = useRef(0)
  const [playbackState, setPlaybackState] = useState<PlaybackState>('stopped')
  const [displayedFps, setDisplayedFps] = useState<number | null>(null)
  const [generation, setGeneration] = useState(0)
  const [rawPreviewEnabled, setRawPreviewEnabled] = useState(false)
  const [Hls, setHls] = useState<typeof HlsPlayer | null>(null)
  const [pageVisible, setPageVisible] = useState(() => !document.hidden)

  const desiredRunning = camera?.desired_running === true
  const streamReady = stream?.ready === true
  const streamUrl = stream?.hls_url || defaultStreamUrl
  const cameraName = camera?.name || 'Traffic camera'

  useEffect(() => {
    const updateVisibility = () => setPageVisible(!document.hidden)
    document.addEventListener('visibilitychange', updateVisibility)
    return () => document.removeEventListener('visibilitychange', updateVisibility)
  }, [])

  useEffect(() => {
    if (!desiredRunning || !apiAvailable || !streamReady) setRawPreviewEnabled(false)
  }, [apiAvailable, desiredRunning, streamReady])

  useEffect(() => {
    onPlaybackState?.(playbackState)
  }, [onPlaybackState, playbackState])

  useEffect(() => {
    const video = videoRef.current
    if (!video) {
      if (!apiAvailable) setPlaybackState('unknown')
      else if (!desiredRunning) setPlaybackState('stopped')
      else if (!rawPreviewEnabled) setPlaybackState('off')
      else if (!pageVisible) setPlaybackState('hidden')
      else if (!streamReady) setPlaybackState('waiting')
      return
    }

    let hls: HlsPlayer | undefined
    let watchdogId = 0
    let fpsSampleId = 0
    let reconnectTimer = 0
    let frameCallbackId: number | null = null
    let lastProgressAt = 0
    let lastVideoTime = -1
    let hasSeenFrame = false
    let userPaused = false
    let recoveringFromHlsError = false
    let unsupported = false
    let disposed = false
    let hasPresentedFrame = false
    let frameTimes: number[] = []
    let qualityBaseline: { frames: number; at: number } | null = null
    let hasQualityFrames = false

    const setState = (state: PlaybackState) => {
      if (!disposed) setPlaybackState(state)
    }
    const reportPlaybackFps = (fps: number | null) => {
      if (disposed) return
      setDisplayedFps(fps)
      onPlaybackFpsChange?.(fps)
    }

    const cleanupSource = () => {
      if (hls) {
        hls.stopLoad()
        hls.destroy()
        hls = undefined
      }
      video.pause()
      video.removeAttribute('src')
      video.load()
    }

    if (!apiAvailable) {
      setState('unknown')
      reportPlaybackFps(null)
      cleanupSource()
      return () => { disposed = true }
    }

    if (!desiredRunning) {
      retryCountRef.current = 0
      setState('stopped')
      reportPlaybackFps(null)
      cleanupSource()
      return () => { disposed = true }
    }

    if (!rawPreviewEnabled) {
      setState('off')
      reportPlaybackFps(null)
      cleanupSource()
      return () => { disposed = true }
    }

    if (!pageVisible) {
      setState('hidden')
      reportPlaybackFps(null)
      cleanupSource()
      return () => { disposed = true }
    }

    if (!streamReady) {
      setState('waiting')
      reportPlaybackFps(null)
      cleanupSource()
      return () => { disposed = true }
    }

    setState('connecting')
    reportPlaybackFps(null)
    if (!Hls) {
      void import('hls.js').then(module => {
        if (!disposed) setHls(() => module.default)
      }).catch(() => { if (!disposed) setState('error') })
      return () => { disposed = true }
    }
    lastProgressAt = Date.now()

    const scheduleReconnect = () => {
      if (disposed || reconnectTimer) return
      if (retryCountRef.current >= maxReconnects) {
        setState('error')
        return
      }
      retryCountRef.current += 1
      const delay = Math.min(retryBaseMs * (2 ** (retryCountRef.current - 1)), retryMaxMs)
      setState('reconnecting')
      reconnectTimer = window.setTimeout(() => {
        reconnectTimer = 0
        if (disposed) return
        setGeneration((current) => current + 1)
      }, delay)
    }

    const markFrameProgress = (time = video.currentTime, decodedFrameCallback = false) => {
      if (disposed) return
      if (!decodedFrameCallback && time <= 0) return
      if (time <= lastVideoTime && hasSeenFrame) return
      lastVideoTime = time
      hasSeenFrame = true
      lastProgressAt = Date.now()
      retryCountRef.current = 0
      if (document.hidden) setState('hidden')
      else if (userPaused) setState('paused')
      else setState('live')
    }

    const onPlaying = () => {
      userPaused = false
      recoveringFromHlsError = false
      if (!document.hidden) setState('connecting')
    }
    const onPause = () => {
      if (hasSeenFrame && !recoveringFromHlsError && !document.hidden && !video.ended) {
        userPaused = true
        setState('paused')
        reportPlaybackFps(null)
      }
    }
    const onNativeError = () => scheduleReconnect()
    const startPlayback = () => {
      if (!pageVisible || !rawPreviewEnabled || !desiredRunning) return
      const livePosition = hls?.liveSyncPosition
      if (livePosition !== null && livePosition !== undefined && Number.isFinite(livePosition)) {
        try { video.currentTime = livePosition } catch { /* wait for the live buffer */ }
      } else if (video.seekable.length > 0) {
        const lastRange = video.seekable.length - 1
        const liveEdge = video.seekable.end(lastRange)
        try { video.currentTime = Math.max(video.seekable.start(lastRange), liveEdge - 0.25) } catch { /* wait for metadata */ }
      }
      lastProgressAt = Date.now()
      void video.play().catch(() => setState('waiting'))
    }

    video.addEventListener('playing', onPlaying)
    video.addEventListener('pause', onPause)
    video.addEventListener('error', onNativeError)

    if (Hls.isSupported()) {
      hls = new Hls({
        lowLatencyMode: true,
        liveSyncDurationCount: 2,
        maxLiveSyncPlaybackRate: 1.2,
        manifestLoadingMaxRetry: 1,
        levelLoadingMaxRetry: 1,
        fragLoadingMaxRetry: 1,
      })
      hls.on(Hls.Events.MEDIA_ATTACHED, () => hls?.loadSource(streamUrl))
      hls.on(Hls.Events.MANIFEST_PARSED, startPlayback)
      hls.on(Hls.Events.ERROR, (_event, data) => {
        if (!data.fatal) return
        setState('stale')
        if (data.type === Hls.ErrorTypes.NETWORK_ERROR) {
          recoveringFromHlsError = true
          hls?.startLoad()
        } else if (data.type === Hls.ErrorTypes.MEDIA_ERROR) {
          recoveringFromHlsError = true
          hls?.recoverMediaError()
        } else scheduleReconnect()
      })
      hls.attachMedia(video)
    } else if (video.canPlayType('application/vnd.apple.mpegurl')) {
      video.src = streamUrl
      video.addEventListener('loadedmetadata', startPlayback)
      video.load()
    } else {
      unsupported = true
      setState('unsupported')
    }

    const supportsFrameCallback = typeof video.requestVideoFrameCallback === 'function'
    const qualityApi = typeof video.getVideoPlaybackQuality === 'function'
    const samplePlaybackRate = () => {
      if (disposed) return
      if (document.hidden || userPaused || unsupported) {
        frameTimes = []
        if (qualityApi) {
          const quality = video.getVideoPlaybackQuality()
          qualityBaseline = {
            frames: Math.max(0, quality.totalVideoFrames - quality.droppedVideoFrames),
            at: performance.now(),
          }
        } else qualityBaseline = null
        reportPlaybackFps(null)
        return
      }
      if (supportsFrameCallback) {
        const now = performance.now()
        frameTimes = frameTimes.filter((time) => now - time <= 1_000)
        reportPlaybackFps(hasPresentedFrame ? frameTimes.length : null)
      } else if (qualityApi) {
        const quality = video.getVideoPlaybackQuality()
        const presentedFrames = Math.max(0, quality.totalVideoFrames - quality.droppedVideoFrames)
        const now = performance.now()
        if (qualityBaseline !== null) {
          const elapsedSeconds = (now - qualityBaseline.at) / 1_000
          const delta = Math.max(0, presentedFrames - qualityBaseline.frames)
          hasQualityFrames ||= delta > 0
          reportPlaybackFps(hasQualityFrames && elapsedSeconds > 0 ? delta / elapsedSeconds : null)
        }
        qualityBaseline = { frames: presentedFrames, at: now }
      } else {
        reportPlaybackFps(null)
      }
    }
    if (!unsupported) fpsSampleId = window.setInterval(samplePlaybackRate, 1_000)
    const watchFrames = () => {
      if (disposed) return
      if (document.hidden) {
        setState('hidden')
      } else if (unsupported) {
        setState('unsupported')
      } else if (userPaused) {
        setState('paused')
      } else if (!supportsFrameCallback && video.readyState >= HTMLMediaElement.HAVE_CURRENT_DATA && video.currentTime > Math.max(0, lastVideoTime) + 0.001) {
        markFrameProgress()
      } else {
        const age = Date.now() - lastProgressAt
        if (age > (hasSeenFrame ? staleAfterMs : startupTimeoutMs)) {
          setState('stale')
          scheduleReconnect()
        }
      }
    }

    if (supportsFrameCallback) {
      const onVideoFrame = (_now: number, metadata: VideoFrameCallbackMetadata) => {
        markFrameProgress(metadata.mediaTime, true)
        hasPresentedFrame = true
        if (!document.hidden && !userPaused) frameTimes.push(_now)
        if (!disposed) frameCallbackId = video.requestVideoFrameCallback(onVideoFrame)
      }
      frameCallbackId = video.requestVideoFrameCallback(onVideoFrame)
    }
    watchdogId = window.setInterval(watchFrames, 1_000)

    return () => {
      disposed = true
      window.clearInterval(watchdogId)
      window.clearInterval(fpsSampleId)
      window.clearTimeout(reconnectTimer)
      if (frameCallbackId !== null && typeof video.cancelVideoFrameCallback === 'function') {
        video.cancelVideoFrameCallback(frameCallbackId)
      }
      video.removeEventListener('playing', onPlaying)
      video.removeEventListener('pause', onPause)
      video.removeEventListener('error', onNativeError)
      video.removeEventListener('loadedmetadata', startPlayback)
      cleanupSource()
      setDisplayedFps(null)
      onPlaybackFpsChange?.(null)
    }
  }, [Hls, apiAvailable, desiredRunning, generation, onPlaybackFpsChange, pageVisible, rawPreviewEnabled, streamReady, streamUrl])

  const retryPlayback = () => {
    retryCountRef.current = 0
    setPlaybackState('connecting')
    setGeneration((current) => current + 1)
  }

  const statusLabel: Record<PlaybackState, string> = {
    off: 'Raw preview off',
    stopped: 'Camera stopped',
    waiting: desiredRunning ? 'Waiting for the stream or playback permission' : 'Camera stopped',
    connecting: 'Connecting to the live stream',
    live: 'Live · frames arriving',
    stale: 'Stream stalled · checking connection',
    reconnecting: 'Reconnecting to the stream',
    paused: 'Playback paused',
    hidden: 'Preview paused while this tab is hidden',
    unknown: 'API unavailable · stream status unknown',
    unsupported: 'This browser cannot play the live stream',
    error: 'Stream unavailable · retry required',
  }
  const overlayLabel = !desiredRunning
    ? apiAvailable ? 'Camera is stopped. Start it when you are ready to preview.' : 'API unavailable. Camera and stream status are unknown.'
    : !apiAvailable
      ? 'API unavailable. Preview stopped until camera status can be confirmed.'
    : !streamReady
      ? 'Camera is running, but the relay has no ready stream yet.'
      : statusLabel[playbackState]

  return (
    <section className="feed-card" aria-labelledby="feed-heading">
      <div className="feed-heading">
        <div>
          <p className="eyebrow">Local camera preview</p>
          <h2 id="feed-heading">{cameraName}</h2>
        </div>
        <span className={`feed-status feed-status--${playbackState} ns-status ns-status--${playbackStatus[playbackState]}`} role="status" aria-live="polite">
          <StatusIcon state={playbackStatus[playbackState]} size={16}/>{statusLabel[playbackState]}
        </span>
      </div>
      <div className="feed-preview-control">
        <div>
          <p className="feed-note">Raw camera preview is optional. The annotated analysis above remains the main live view.</p>
          {!desiredRunning && <p className="subtle-copy">Start capture and analysis before opening a raw preview.</p>}
        </div>
        <button
          className="button button--secondary"
          type="button"
          aria-pressed={rawPreviewEnabled}
          aria-controls="raw-camera-video"
          disabled={!apiAvailable || !desiredRunning || !streamReady}
          onClick={() => setRawPreviewEnabled((enabled) => !enabled)}
        >
          {rawPreviewEnabled ? 'Hide raw preview' : 'Show raw preview'}
        </button>
      </div>
      {rawPreviewEnabled && (
        <div className="video-frame">
          <video id="raw-camera-video" ref={videoRef} autoPlay muted playsInline controls />
          {playbackState !== 'live' && <div className="video-overlay">{overlayLabel}</div>}
        </div>
      )}
      <div className="feed-footer">
        <p className="feed-note">{rawPreviewEnabled
          ? <>Browser-displayed: <strong>{displayedFps === null ? '—' : `${displayedFps.toFixed(1)} fps`}</strong> · playback rate is not camera FPS.</>
          : 'Raw preview is not downloading or playing while hidden.'}</p>
        {rawPreviewEnabled && apiAvailable && desiredRunning && streamReady && playbackState !== 'live' && (
          <button className="button button--secondary" type="button" onClick={retryPlayback}>
            Retry preview
          </button>
        )}
      </div>
    </section>
  )
}
