import { useEffect, useMemo, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import {
  activateRegistryCamera,
  createRegistryCamera,
  createRegistrySite,
  getRegistryCameras,
  getRegistrySites,
  getRegistryStatus,
  getRegistryTracks,
} from './api'
import type { RegistryCamera, RegistrySite, RegistryStatus, RegistryTrack } from './api'
import { StatusChip } from './ui/StatusChip'
import { Icon, VehicleIcon } from './ui/icons'
import './RegistryPanel.css'

/** Read-only view of what the registry already loaded, for the Live setup checklist. */
export type RegistrySummary = {
  sitesLoaded: boolean
  siteCount: number
  cameras: RegistryCamera[]
  status: RegistryStatus | null
  activeUsable: boolean
}

type Props = {
  surveyOnly?: boolean
  apiAvailable: boolean
  pipelineStopped: boolean
  onStartEligibilityChange: (eligible: boolean) => void
  onCamerasChange?: (cameras: RegistryCamera[]) => void
  onSummaryChange?: (summary: RegistrySummary) => void
}

const refreshIntervalMs = 2_500
const expectedMediaPath = 'alain-camera-01'
const observedLabels = ['person', 'bicycle', 'car', 'motorcycle', 'bus', 'truck']

function formatRegistryTime(value: string | null | undefined, timeZone = 'Asia/Dubai') {
  if (!value) return 'Not reported'
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : new Intl.DateTimeFormat(undefined, {
    year: 'numeric', month: 'short', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit',
    timeZone,
  }).format(date)
}

function formatBytes(value: number | null | undefined) {
  if (value === null || value === undefined || !Number.isFinite(value) || value < 0) return 'Not reported'
  if (value < 1024) return `${value} B`
  const units = ['KB', 'MB', 'GB']
  let amount = value / 1024
  let unit = units[0]
  for (let index = 1; amount >= 1024 && index < units.length; index += 1) {
    amount /= 1024
    unit = units[index]
  }
  return `${amount.toFixed(amount >= 10 ? 0 : 1)} ${unit}`
}

function formatAge(seconds: number | null | undefined) {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds < 0) return 'None'
  if (seconds < 60) return `${Math.floor(seconds)} sec`
  if (seconds < 3_600) return `${Math.floor(seconds / 60)} min`
  return `${Math.floor(seconds / 3_600)} hr ${Math.floor((seconds % 3_600) / 60)} min`
}

function errorText(error: unknown, fallback: string) {
  return error instanceof Error ? error.message : fallback
}

function activeCameraIsUsable(status: RegistryStatus | null) {
  const camera = status?.active_camera
  return Boolean(
    camera
    && status?.active_camera_id === camera.id
    && camera.is_enabled
    && camera.media_path === expectedMediaPath,
  )
}

export function RegistryPanel({ apiAvailable, pipelineStopped, onStartEligibilityChange, onCamerasChange, onSummaryChange, surveyOnly = false }: Props) {
  const [sites, setSites] = useState<RegistrySite[]>([])
  const [cameras, setCameras] = useState<RegistryCamera[]>([])
  const [registryStatus, setRegistryStatus] = useState<RegistryStatus | null>(null)
  const [tracks, setTracks] = useState<RegistryTrack[]>([])
  const [registryError, setRegistryError] = useState<string | null>(null)
  const [catalogError, setCatalogError] = useState<string | null>(null)
  const [tracksError, setTracksError] = useState<string | null>(null)
  const [mutationError, setMutationError] = useState<string | null>(null)
  const [catalogLoaded, setCatalogLoaded] = useState(false)
  const [checkedAt, setCheckedAt] = useState<string | null>(null)
  const [refreshing, setRefreshing] = useState(true)
  const [mutation, setMutation] = useState<string | null>(null)
  const [siteName, setSiteName] = useState('')
  const [siteTimezone, setSiteTimezone] = useState('Asia/Dubai')
  const [cameraSiteId, setCameraSiteId] = useState('')
  const [cameraName, setCameraName] = useState('')
  const [cameraMediaPath, setCameraMediaPath] = useState(expectedMediaPath)
  const refreshRef = useRef<((includeCatalogs?: boolean) => void) | null>(null)
  const refreshGenerationRef = useRef(0)

  const activeCamera = registryStatus?.active_camera ?? null
  const activeSiteTimezone = sites.find((site) => site.id === activeCamera?.site_id)?.timezone_name ?? 'Asia/Dubai'
  const canStart = apiAvailable && activeCameraIsUsable(registryStatus) && !registryStatus?.pipeline_running

  useEffect(() => {
    onStartEligibilityChange(canStart)
  }, [canStart, onStartEligibilityChange])

  useEffect(() => { onCamerasChange?.(cameras) }, [cameras, onCamerasChange])

  useEffect(() => {
    onSummaryChange?.({
      sitesLoaded: catalogLoaded,
      siteCount: sites.length,
      cameras,
      status: registryStatus,
      activeUsable: apiAvailable && activeCameraIsUsable(registryStatus),
    })
  }, [apiAvailable, cameras, catalogLoaded, onSummaryChange, registryStatus, sites.length])

  useEffect(() => {
    const firstSite = sites[0]
    if (!firstSite) {
      setCameraSiteId('')
      return
    }
    if (!sites.some((site) => site.id === cameraSiteId)) setCameraSiteId(firstSite.id)
  }, [sites, cameraSiteId])

  useEffect(() => {
    if (!apiAvailable) {
      setRegistryStatus(null)
      setTracks([])
      setRegistryError('API unavailable. Registry and persistence status are unknown.')
      setRefreshing(false)
      return
    }

    let active = true
    let timer = 0
    let controller: AbortController | null = null
    let pendingCatalogRefresh = false

    const refresh = async (includeCatalogs = false) => {
      if (!active || controller) return
      controller = new AbortController()
      const currentController = controller
      const requestGeneration = refreshGenerationRef.current
      const isCurrent = () => active && requestGeneration === refreshGenerationRef.current
      setRefreshing(true)
      try {
        const nextStatus = await getRegistryStatus(currentController.signal)
        if (!isCurrent()) return
        setRegistryStatus(nextStatus)
        setRegistryError(null)
        setCheckedAt(new Date().toISOString())

        try {
          const cameraResult = await getRegistryCameras(currentController.signal)
          if (!isCurrent()) return
          setCameras(cameraResult.items)
          if (includeCatalogs) {
            const siteResult = await getRegistrySites(currentController.signal)
            if (!isCurrent()) return
            setSites(siteResult.items)
            setCatalogLoaded(true)
          }
          setCatalogError(null)
        } catch (error) {
          if (!isCurrent() || currentController.signal.aborted) return
          if (includeCatalogs) setCatalogLoaded(false)
          setCatalogError(errorText(error, 'Could not load registered sites and cameras.'))
        }

        if (!surveyOnly && nextStatus.active_camera_id) {
          try {
            const result = await getRegistryTracks(nextStatus.active_camera_id, 25, null, currentController.signal)
            if (!isCurrent()) return
            setTracks(result.items)
            setTracksError(null)
          } catch (error) {
            if (!isCurrent() || currentController.signal.aborted) return
            setTracksError(errorText(error, 'Could not load recent saved tracks.'))
          }
        } else {
          setTracks([])
          setTracksError(null)
        }
      } catch (error) {
        if (isCurrent() && !currentController.signal.aborted) {
          setRegistryStatus(null)
          setTracks([])
          setRegistryError(errorText(error, 'Could not read registry status.'))
        }
      } finally {
        if (controller === currentController) controller = null
        if (active) {
          setRefreshing(false)
          const includeCatalogsNext = pendingCatalogRefresh
          pendingCatalogRefresh = false
          timer = window.setTimeout(() => { void refresh(includeCatalogsNext) }, includeCatalogsNext ? 0 : refreshIntervalMs)
        }
      }
    }

    refreshRef.current = (includeCatalogs = true) => {
      window.clearTimeout(timer)
      if (controller) {
        pendingCatalogRefresh ||= includeCatalogs
        return
      }
      void refresh(includeCatalogs)
    }
    void refresh(true)

    return () => {
      active = false
      window.clearTimeout(timer)
      controller?.abort()
      refreshRef.current = null
    }
  }, [apiAvailable, surveyOnly])

  const savedByLabel = useMemo(() => observedLabels.map((label) => [
    label,
    registryStatus?.persistence.saved_by_label?.[label] ?? 0,
  ] as const), [registryStatus?.persistence.saved_by_label])

  const submitSite = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!apiAvailable || mutation || !catalogLoaded || registryError) return
    setMutation('site')
    setMutationError(null)
    try {
      const result = await createRegistrySite({ name: siteName.trim(), timezone_name: siteTimezone.trim() || 'Asia/Dubai' })
      setSites((current) => current.some((site) => site.id === result.site.id)
        ? current.map((site) => site.id === result.site.id ? result.site : site)
        : [...current, result.site])
      setSiteName('')
      setCameraSiteId(result.site.id)
      refreshRef.current?.(true)
    } catch (error) {
      setMutationError(errorText(error, 'Could not save the site.'))
    } finally {
      setMutation(null)
    }
  }

  const submitCamera = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault()
    if (!apiAvailable || mutation || !catalogLoaded || registryError || !cameraSiteId) return
    setMutation('camera')
    setMutationError(null)
    try {
      const result = await createRegistryCamera({
        site_id: cameraSiteId,
        name: cameraName.trim(),
        media_path: cameraMediaPath.trim(),
      })
      setCameras((current) => current.some((camera) => camera.id === result.camera.id)
        ? current.map((camera) => camera.id === result.camera.id ? result.camera : camera)
        : [...current, result.camera])
      setCameraName('')
      refreshRef.current?.(true)
    } catch (error) {
      setMutationError(errorText(error, 'Could not save the camera.'))
    } finally {
      setMutation(null)
    }
  }

  const activateCamera = async (camera: RegistryCamera) => {
    if (!apiAvailable || mutation || !pipelineStopped || registryStatus?.pipeline_running || !camera.is_enabled || camera.media_path !== expectedMediaPath) return
    setMutation(`activate:${camera.id}`)
    setMutationError(null)
    try {
      const result = await activateRegistryCamera(camera.id)
      refreshGenerationRef.current += 1
      setCameras((current) => current.map((item) => ({ ...item, is_active: item.id === result.active_camera.id })))
      setRegistryStatus((current) => current ? {
        ...current,
        active_camera_id: result.active_camera.id,
        active_camera: result.active_camera,
        can_activate: result.can_activate,
        reason: result.reason,
      } : current)
      setTracks([])
      refreshRef.current?.(true)
    } catch (error) {
      setMutationError(errorText(error, 'Could not activate this camera.'))
      refreshRef.current?.(true)
    } finally {
      setMutation(null)
    }
  }

  const persistence = registryStatus?.persistence
  const persistenceLabel = persistence?.status === 'ok'
    ? 'Healthy'
    : persistence?.status === 'pending'
      ? 'Writes pending'
      : persistence?.status === 'error'
        ? 'Error'
        : 'Unknown'

  return (
    <section className="panel registry-panel" aria-labelledby="registry-heading">
      <div className="panel-heading">
        <div>
          {!surveyOnly && <p className="eyebrow">Setup and persistence</p>}
          <h2 id="registry-heading">Sites and cameras</h2>
        </div>
        <div className="registry-heading-actions">
          <span className={`registry-pill registry-pill--${persistence?.status ?? 'unknown'}`} role="status">
            <StatusChip
              state={persistence?.status === 'ok' ? 'ok' : persistence?.status === 'pending' ? 'warning' : persistence?.status === 'error' ? 'critical' : 'off'}
              label={`Persistence ${persistenceLabel}`}/>
          </span>
          <button className="button button--secondary registry-refresh" type="button" onClick={() => refreshRef.current?.(true)} disabled={refreshing || !apiAvailable}>
            <Icon name="refresh" size={16}/>{refreshing ? 'Refreshing…' : 'Refresh registry'}
          </button>
        </div>
      </div>

      {!apiAvailable && <p className="notice notice--error" role="alert">API unavailable. Registry and persistence status are unknown.</p>}
      {registryError && apiAvailable && <div className="registry-error-row"><p className="notice notice--error" role="alert">{registryError}</p><button className="button button--secondary" type="button" onClick={() => refreshRef.current?.(true)} disabled={refreshing}>Retry</button></div>}
      {catalogError && <div className="registry-error-row"><p className="notice notice--error" role="alert">Registry lists could not be loaded: {catalogError}</p><button className="button button--secondary" type="button" onClick={() => refreshRef.current?.(true)} disabled={refreshing}>Retry</button></div>}
      {mutationError && <p className="notice notice--error" role="alert">{mutationError}</p>}

      <div className="registry-active" aria-live="polite">
        <div>
          <span className="registry-label">Active site</span>
          <strong>{activeCamera?.site_name ?? 'No active site'}</strong>
        </div>
        <div>
          <span className="registry-label">Active camera</span>
          <strong>{activeCamera ? activeCamera.name : 'No active camera'}</strong>
          <small>{activeCamera ? `Media path: ${activeCamera.media_path}` : (registryStatus?.reason ?? 'Register and activate an eligible camera.')}</small>
        </div>
        <div>
          <span className="registry-label">Last registry check</span>
          <strong>{formatRegistryTime(checkedAt, activeSiteTimezone)}</strong>
        </div>
      </div>

      {registryStatus?.reason && (
        <p className="registry-hint" role="status">{registryStatus.reason === 'pipeline_running'
          ? 'Stop capture and analysis before changing the active camera.'
          : registryStatus.reason === 'unsupported_media_path'
            ? `Only the configured live stream path “${expectedMediaPath}” can be activated.`
            : registryStatus.reason === 'camera_disabled'
              ? 'The selected camera is disabled and cannot be activated.'
              : 'Choose and activate a registered camera to enable capture.'}</p>
      )}

      <div className="registry-forms">
        <form className="registry-form" onSubmit={(event) => void submitSite(event)}>
          <h3>Register a site</h3>
          <label>
            Site name
            <input value={siteName} onChange={(event) => setSiteName(event.target.value)} required maxLength={160} disabled={!apiAvailable || !catalogLoaded || registryError !== null || mutation !== null} />
          </label>
          <label>
            Time zone
            <input value={siteTimezone} onChange={(event) => setSiteTimezone(event.target.value)} required maxLength={64} disabled={!apiAvailable || !catalogLoaded || registryError !== null || mutation !== null} />
          </label>
          <button type="submit" className="ns-btn--primary" disabled={!apiAvailable || !catalogLoaded || registryError !== null || mutation !== null}>{mutation === 'site' ? 'Saving site…' : 'Save site'}</button>
        </form>

        <form className="registry-form" onSubmit={(event) => void submitCamera(event)}>
          <h3>Register a camera</h3>
          <label>
            Site
            <select value={cameraSiteId} onChange={(event) => setCameraSiteId(event.target.value)} required disabled={!apiAvailable || !catalogLoaded || registryError !== null || mutation !== null || sites.length === 0}>
              {sites.length === 0 ? <option value="">Create a site first</option> : sites.map((site) => <option value={site.id} key={site.id}>{site.name}</option>)}
            </select>
          </label>
          <label>
            Camera name
            <input value={cameraName} onChange={(event) => setCameraName(event.target.value)} required maxLength={120} disabled={!apiAvailable || !catalogLoaded || registryError !== null || mutation !== null || sites.length === 0} />
          </label>
          <label>
            Media path
            <input value={cameraMediaPath} onChange={(event) => setCameraMediaPath(event.target.value)} required maxLength={160} disabled={!apiAvailable || !catalogLoaded || registryError !== null || mutation !== null || sites.length === 0} />
          </label>
          <p className="registry-form-note">Use <code>{expectedMediaPath}</code> for the host USB camera.</p>
          <button type="submit" className="ns-btn--primary" disabled={!apiAvailable || !catalogLoaded || registryError !== null || mutation !== null || sites.length === 0}>{mutation === 'camera' ? 'Saving camera…' : 'Save camera'}</button>
        </form>
      </div>

      <div className="registry-section">
        <div className="registry-section-heading">
          <div><h3>Registered cameras</h3><p>Activation is explicit and only allowed while capture and analysis are stopped.</p></div>
          <span>{cameras.length} registered</span>
        </div>
        {cameras.length === 0 ? <p className="registry-empty"><Icon name="nocamera" size={20}/>No registered cameras yet. Register a site, then the camera, using the forms above.</p> : (
          <ul className="registry-camera-list">
            {cameras.map((camera) => {
              const isActive = registryStatus?.active_camera_id === camera.id
              const canActivate = apiAvailable && pipelineStopped && !registryStatus?.pipeline_running && camera.can_activate && camera.is_enabled && camera.media_path === expectedMediaPath && !isActive && mutation === null
              const cameraReason = !pipelineStopped || registryStatus?.pipeline_running
                ? 'Stop capture and analysis before changing cameras.'
                : !camera.is_enabled
                  ? 'This camera is disabled.'
                  : camera.media_path !== expectedMediaPath
                    ? `Unsupported path. Expected ${expectedMediaPath}.`
                    : !camera.can_activate
                      ? 'The registry has not marked this camera eligible yet.'
                    : null
              return (
                <li key={camera.id} className="registry-camera-row" data-active={isActive || undefined}>
                  <Icon name="camera" size={20} className="registry-camera-icon"/>
                  <div>
                    <strong>{camera.name}</strong>
                    <span>{camera.site_name} · {camera.media_path} · {camera.is_enabled ? 'Enabled' : 'Disabled'}</span>
                    {isActive && <span className="registry-active-badge">Active selection</span>}
                    {!isActive && cameraReason && <small>{cameraReason}</small>}
                  </div>
                  <button className={isActive ? 'button button--secondary' : canActivate ? 'ns-btn--primary' : ''} type="button" onClick={() => void activateCamera(camera)} disabled={!canActivate}>
                    {mutation === `activate:${camera.id}` ? 'Activating…' : isActive ? 'Active' : 'Activate for live capture'}
                  </button>
                </li>
              )
            })}
          </ul>
        )}
      </div>

      {persistence?.disk_warning && <p className="notice notice--error" role="alert">
        Low storage. Only {formatBytes(persistence.disk_free_bytes)} remains on the queue drive. Save a backup and free space before starting another recording.
      </p>}
      {persistence?.outbox_warning && <p className="notice notice--error" role="alert">
        The durable queue is near capacity. Check the database connection before starting more work.
        {persistence.outbox_seconds_remaining != null && <> At the current growth rate the queue may fill in {formatAge(persistence.outbox_seconds_remaining)}.</>}
      </p>}
      {surveyOnly && (persistence?.error || (persistence?.dropped_count ?? 0) > 0) && <p className="notice notice--error" role="alert">{persistence?.error ? `Track saving: ${persistence.error}. ` : ''}{(persistence?.dropped_count ?? 0) > 0 ? `${persistence?.dropped_count} track events were not saved.` : ''}</p>}
      {!surveyOnly && <><div className="registry-section">
        <div className="registry-section-heading">
          <div><h3>Persistence summary</h3><p>Saved observed track records by generic model label; these are not traffic volumes.</p></div>
          <span>{persistence?.saved_tracks ?? '—'} saved records</span>
        </div>
        {persistence?.error && <p className="notice notice--error" role="alert">Persistence error: {persistence.error}</p>}
        {(persistence?.dropped_count ?? 0) > 0 && (
          <p className="notice notice--error" role="alert">
            Persistence has rejected {persistence?.dropped_count} track events. Some records were not saved; this cumulative loss counter remains visible after recovery.
          </p>
        )}
        <p className="registry-pending">Persistence status: <strong>{persistenceLabel}</strong> · pending writes: <strong>{persistence?.pending ?? '—'}</strong></p>
        <p className="registry-pending">Last successful save: <strong>{formatRegistryTime(persistence?.last_success_at, activeSiteTimezone)}</strong></p>
        {(persistence?.outbox_pending_bytes !== undefined || persistence?.outbox_disk_bytes !== undefined || persistence?.oldest_pending_age_seconds !== undefined) && (
          <p className="registry-pending">
            Durable queue: <strong>{formatBytes(persistence?.outbox_pending_bytes)}</strong> waiting · <strong>{formatBytes(persistence?.outbox_disk_bytes)}</strong> on disk · oldest pending <strong>{formatAge(persistence?.oldest_pending_age_seconds)}</strong>
          </p>
        )}
        {persistence?.outbox_payload_limit != null && (
          <p className="registry-pending">
            Queue limit <strong>{formatBytes(persistence.outbox_payload_limit)}</strong> {'\u00b7'} drive free <strong>{formatBytes(persistence.disk_free_bytes)}</strong>
            {persistence.outbox_seconds_remaining != null && <> {'\u00b7'} projected time to fill <strong>{formatAge(persistence.outbox_seconds_remaining)}</strong></>}
          </p>
        )}
        <ul className="registry-label-counts" aria-label="Saved records by observed model label">
          {savedByLabel.map(([label, count]) => <li key={label}><span><VehicleIcon kind={label} size={20}/>{label}</span><strong>{count.toLocaleString()}</strong></li>)}
        </ul>
      </div>

      <div className="registry-section">
        <div className="registry-section-heading">
          <div><h3>Recent saved tracks</h3><p>Observed labels remain separate from the study vehicle class. No LV/MV/HV class is assigned.</p></div>
          <span>{tracks.length} recent records</span>
        </div>
        {tracksError && <p className="notice notice--error" role="alert">Recent track read failed: {tracksError}</p>}
        {!registryStatus?.active_camera_id
          ? <p className="registry-empty">Activate a camera to view its persisted tracks.</p>
          : tracks.length === 0
            ? <p className="registry-empty">No saved track records for the active camera yet.</p>
            : (
              <div className="registry-track-table-wrap">
                <table className="registry-track-table">
                  <thead><tr><th scope="col">Observed label</th><th scope="col">Study class</th><th scope="col">Session · track</th><th scope="col">Started</th><th scope="col">Last seen</th><th scope="col">Confidence</th><th scope="col">Status</th></tr></thead>
                  <tbody>
                    {tracks.map((track) => (
                      <tr key={track.id}>
                        <td>{track.observed_label ?? 'Unknown label (legacy record)'}</td>
                        <td>Not classified</td>
                        <td title={track.session_id ?? undefined}>
                          {track.session_id ? `${track.session_id.slice(0, 8)} · #${track.source_track_id ?? '—'}` : `Legacy · #${track.source_track_id ?? '—'}`}
                        </td>
                        <td>{formatRegistryTime(track.started_at, activeSiteTimezone)}</td>
                        <td>{formatRegistryTime(track.last_seen_at, activeSiteTimezone)}</td>
                        <td>{Number.isFinite(track.confidence) ? `${(track.confidence * 100).toFixed(0)}%` : '—'}</td>
                        <td>{track.end_reason ? `Closed · ${track.end_reason}` : 'Open record'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
      </div>

      <p className="registry-footer-note">Recent records come from saved tracks. Track IDs can change after occlusion or reconnection; these records are not movement counts or validated LV/MV/HV classifications.</p></>}
    </section>
  )
}
