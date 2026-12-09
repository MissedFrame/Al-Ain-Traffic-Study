import { useEffect, useRef, useState } from 'react'
import type { FormEvent, ReactNode } from 'react'
import type { RegistryCamera } from './api'
import { recordingLabel, studyOutcome } from './RemoteCapturePanel'
import { createRemoteInvite, listRemoteInvites, RemoteRequestError, remoteRecordingUrl, revokeRemoteInvite } from './remoteCaptureApi'
import type { RemoteInviteList } from './remoteCaptureApi'

const forwardedOriginKey = 'al-ain-visitor-forwarded-origin'

function forwardedOrigin(value: string, allowLocal = false) {
  const input = value.trim()
  if (!/^https?:\/\/[^/@\\?#\s]+(?:\/(?:guest)?)?$/i.test(input)) {
    throw new Error('Enter the HTTPS Forwarded Address from VS Code Ports.')
  }
  const address = new URL(input)
  if (allowLocal && address.protocol === 'http:' && address.hostname === '127.0.0.1') return address.origin

  const hostname = address.hostname.replace(/\.$/, '')
  const loopback = hostname === 'localhost' || hostname.endsWith('.localhost') || /^127(?:\.\d{1,3}){3}$/.test(hostname)
    || hostname === '[::1]' || /^\[::(?:ffff:)?7f[0-9a-f]{2}:[0-9a-f]+\]$/.test(hostname)
  if (address.protocol !== 'https:' || loopback) {
    throw new Error('Enter the public HTTPS Forwarded Address from VS Code Ports.')
  }

  const tunnelPort = /^[^.]+-(\d+)\./.exec(hostname)?.[1]
  if (hostname.endsWith('.devtunnels.ms') && tunnelPort && tunnelPort !== '5180') {
    throw new Error('This VS Code address forwards a different port. Copy the Forwarded Address for port 5180.')
  }
  return address.origin
}

function savedForwardedOrigin() {
  try {
    const value = window.localStorage.getItem(forwardedOriginKey)
    return value ? forwardedOrigin(value) : ''
  } catch { return '' }
}

function dateText(value: string) {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? 'Unknown' : date.toLocaleString()
}

function message(error: unknown) { return error instanceof Error ? error.message : 'The invitation request could not complete.' }

type GeneratedInvitation = { id: string; url: string; expiresAt: string }
  | { id: string; status: 'redeemed' | 'expired' | 'revoked' }

function settleInvitation(current: GeneratedInvitation | null, now: number, status?: string): GeneratedInvitation | null {
  if (!current || 'status' in current) return current
  if (status === 'redeemed' || status === 'expired' || status === 'revoked') return { id: current.id, status }
  return status !== 'available' && Date.parse(current.expiresAt) <= now
    ? { id: current.id, status: 'expired' }
    : current
}

type Props = {
  apiAvailable: boolean
  cameras: RegistryCamera[]
  onRunActiveChange?: (active: boolean) => void
  studio?: boolean
  visible?: boolean
  children?: ReactNode
}

export function RemoteInvitesPanel({
  apiAvailable, cameras, onRunActiveChange, studio = false, visible = true, children,
}: Props) {
  const [items, setItems] = useState<RemoteInviteList | null>(null)
  const [disabled, setDisabled] = useState(false)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [feedback, setFeedback] = useState<string | null>(null)
  const [savedOrigin, setSavedOrigin] = useState(() => studio ? savedForwardedOrigin() : '')
  const [origin, setOrigin] = useState(savedOrigin)
  const [setupOpen, setSetupOpen] = useState(false)
  const [assignmentOpen, setAssignmentOpen] = useState(false)
  const [cameraId, setCameraId] = useState('')
  const [confirmed, setConfirmed] = useState(false)
  const [working, setWorking] = useState(false)
  const [refreshVersion, refresh] = useState(0)
  const [generated, setGenerated] = useState<GeneratedInvitation | null>(null)
  const linkInput = useRef<HTMLInputElement>(null)
  const originInput = useRef<HTMLInputElement>(null)
  const linkSetup = useRef<HTMLDetailsElement>(null)
  const viewpointSetup = useRef<HTMLDetailsElement>(null)
  const operation = useRef(false)
  const eligible = cameras.filter((camera) => camera.is_enabled)
  const selected = eligible.some((camera) => camera.id === cameraId)
  const assignViewpoint = !studio || (assignmentOpen && cameraId !== '')
  const invitationOrigin = savedOrigin && !setupOpen ? savedOrigin : origin

  useEffect(() => {
    if (!visible || !apiAvailable || disabled) return
    const controller = new AbortController()
    if (studio) {
      const resumedAt = Date.now()
      setGenerated((current) => settleInvitation(current, resumedAt))
    }
    let timer = 0
    const poll = async () => {
      try {
        const result = await listRemoteInvites(controller.signal)
        if (controller.signal.aborted || operation.current) return
        setItems(result)
        if (studio) {
          const observedAt = Date.now()
          setGenerated((current) => settleInvitation(current, observedAt,
            result.invites.find((invitation) => invitation.invite_id === current?.id)?.state))
        }
        onRunActiveChange?.(Boolean(result.active_run && result.active_run.state !== 'stopped' && result.active_run.state !== 'failed'))
        setLoadError(null)
      } catch (error) {
        if (controller.signal.aborted || operation.current) return
        if (!studio && error instanceof RemoteRequestError && error.status === 404) {
          setDisabled(true)
          onRunActiveChange?.(false)
        } else setLoadError(message(error))
      } finally {
        if (!controller.signal.aborted) timer = window.setTimeout(() => { void poll() }, 2500)
      }
    }
    void poll()
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [apiAvailable, disabled, onRunActiveChange, refreshVersion, studio, visible])

  if (disabled || (!apiAvailable && !items)) return null

  const ready = apiAvailable && items !== null && !working && (!studio || !loadError)
  const shareable = generated && 'url' in generated ? generated : null
  const invitationFeedback = generated && 'status' in generated
    ? `Invitation ${generated.status}. Create a new invitation to share another link.`
    : feedback

  async function issue(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (operation.current || !ready || (assignViewpoint && (!selected || !confirmed))) return
    setError(null)
    setFeedback(null)
    let validatedOrigin: string
    try { validatedOrigin = forwardedOrigin(invitationOrigin, !studio) }
    catch (error) {
      setError(error instanceof TypeError ? 'Enter a valid HTTPS Forwarded Address from VS Code Ports.' : message(error))
      if (linkSetup.current) linkSetup.current.open = true
      originInput.current?.focus()
      return
    }

    const address = new URL('/guest', validatedOrigin)
    operation.current = true
    setWorking(true)
    try {
      const result = await createRemoteInvite(assignViewpoint ? cameraId : undefined)
      if (studio) {
        setSavedOrigin(validatedOrigin)
        setOrigin(validatedOrigin)
        try { window.localStorage.setItem(forwardedOriginKey, validatedOrigin) } catch { /* The link still works. */ }
        if (linkSetup.current) linkSetup.current.open = false
        if (viewpointSetup.current) viewpointSetup.current.open = false
      }
      address.hash = new URLSearchParams({ invite: result.token }).toString()
      setGenerated({ id: result.invite_id, url: address.href, expiresAt: result.expires_at })
      setConfirmed(false)
      setFeedback('Invitation created. Copy the link to share it.')
    } catch (error) {
      setError(error instanceof RemoteRequestError ? message(error) : 'Invitation creation could not be confirmed. Check the list before trying again.')
    } finally {
      operation.current = false
      setWorking(false)
      refresh((value) => value + 1)
    }
  }

  async function revoke(id: string) {
    if (operation.current || !ready) return
    operation.current = true
    setWorking(true)
    setError(null)
    setFeedback(null)
    try {
      await revokeRemoteInvite(id)
      setGenerated((link) => link?.id === id ? null : link)
      setFeedback('Invitation revoked.')
    } catch (error) { setError(message(error)) }
    finally {
      operation.current = false
      setWorking(false)
      refresh((value) => value + 1)
    }
  }

  async function copy() {
    if (!shareable) return
    try {
      await navigator.clipboard.writeText(shareable.url)
      setFeedback('Invitation link copied.')
    } catch {
      linkInput.current?.focus()
      linkInput.current?.select()
      setFeedback('Copy the selected invitation link.')
    }
  }

  const run = items?.active_run
  const downloads = [...(run ? [run] : []), ...(items?.recent_runs ?? []).filter((entry) => entry.id !== run?.id)]
    .filter((entry) => entry.download_available && (entry.recording_status === 'complete' || entry.recording_status === 'partial'))
  const activeStudy = run ? studyOutcome(run) : null
  const cameraName = (id: string | null) => id === null ? 'Unassigned'
    : cameras.find((camera) => camera.id === id)?.name ?? 'Registered camera'
  const statusClass = studio ? 'review-studio__feedback' : 'notice'
  const errorClass = `${statusClass} ${statusClass}--error`
  const secondaryButtonClass = studio ? 'review-studio__secondary' : 'button button--secondary'
  const originField = <>
    <label>VS Code Forwarded Address
      <input ref={originInput} type="url" value={origin} onChange={(event) => setOrigin(event.target.value)}
        autoComplete="off" required disabled={!ready} aria-describedby="remote-origin-help" />
    </label>
    <p className="registry-form-note" id="remote-origin-help">Copy the HTTPS Forwarded Address for port 5180 from the VS Code Ports view.</p>
  </>
  const viewpointFields = <>
    <label>Registered viewpoint
      <select value={cameraId} onChange={(event) => { setCameraId(event.target.value); setConfirmed(false) }}
        required={!studio} disabled={!ready || eligible.length === 0}>
        <option value="">{studio ? 'No viewpoint assigned' : 'Choose an enabled viewpoint'}</option>
        {eligible.map((camera) => <option key={camera.id} value={camera.id}>{camera.name} · {camera.site_name}</option>)}
      </select>
    </label>
    {(!studio || selected) && <label className="remote-invite-confirm">
      <input type="checkbox" checked={confirmed} onChange={(event) => setConfirmed(event.target.checked)}
        required disabled={!ready || !selected} />
      I confirm this viewpoint matches the visitor’s camera position and framing.
    </label>}
  </>
  return (
    <section className={`${studio ? 'review-studio__section' : 'panel'} remote-invite-panel`} aria-labelledby="remote-invite-heading">
      <div className={studio ? 'review-studio__section-heading' : 'panel-heading'}>
        <div>
          <h2 id="remote-invite-heading">Browser camera invitations</h2>
          <p className={studio ? 'review-studio__subtle' : 'subtle-copy'}>{studio
            ? 'Invite a visitor to record video with live analysis. Study counts and tracks require an assigned viewpoint.'
            : 'Invite a visitor to record and analyse video from their camera for a registered viewpoint.'}</p>
        </div>
      </div>
      {!studio && children}
      {studio && !items && !loadError && <p className="review-studio__subtle" role="status">Loading invitation service…</p>}
      {run && <p className={statusClass}>
        {run.state === 'stopping' ? 'Finishing the visitor session.' : 'Visitor session active.'}{' '}
        {run.frames_analysed.toLocaleString()} frames analysed · {run.chunks_saved.toLocaleString()} video chunks saved.
        {run.analysis_status === 'failed' && ' Live analysis ended early.'}
        {activeStudy && ' ' + activeStudy}
      </p>}
      {loadError && <p className={errorClass} role="alert">{loadError}</p>}
      {error && <p className={errorClass} role="alert">{error}</p>}
      {invitationFeedback && <p className={statusClass} role="status">{invitationFeedback}</p>}
      <form className="registry-form" noValidate onSubmit={(event) => void issue(event)}>
        {studio && savedOrigin ? <details className="review-studio__visitor-setup" ref={linkSetup}
          onToggle={(event) => setSetupOpen(event.currentTarget.open)}>
          <summary>Visitor link setup</summary>
          {originField}
        </details> : originField}
        {studio ? <details className="review-studio__visitor-setup" ref={viewpointSetup} onToggle={(event) => {
          const open = event.currentTarget.open
          setAssignmentOpen(open)
          if (!open) { setCameraId(''); setConfirmed(false) }
        }}>
          <summary>Assign to a study viewpoint</summary>
          {viewpointFields}
          {children}
        </details> : viewpointFields}
        <button type="submit" className="ns-btn--primary" disabled={!ready || !invitationOrigin.trim() || (assignViewpoint && (!selected || !confirmed))}>
          Create invitation
        </button>
      </form>
      {shareable && <div className="registry-form remote-invite-link">
        <label>Invitation link
          <input ref={linkInput} readOnly value={shareable.url} onFocus={(event) => event.target.select()} />
        </label>
        <div><button type="button" className={secondaryButtonClass} onClick={() => void copy()}>Copy invitation link</button></div>
        <p className="registry-form-note">The invitation can be opened once and expires at {dateText(shareable.expiresAt)}.</p>
      </div>}
      {studio && run && <p className="review-studio__subtle">Revoking the active invitation stops its visitor’s recording.</p>}
      {items && items.invites.length > 0 && <ul className="remote-invite-list" aria-label="Invitations">
        {items.invites.map((invite) => <li key={invite.invite_id}>
          <span>{cameraName(invite.camera_id)} · {invite.state} · Expires {dateText(invite.expires_at)}</span>
          {invite.state !== 'expired' && invite.state !== 'revoked'
            && <button type="button" className="ns-btn--danger-quiet" disabled={!ready} onClick={() => void revoke(invite.invite_id)}>Revoke</button>}
        </li>)}
      </ul>}
      {downloads.length > 0 && <>
        <h3 className="remote-download-heading">Recent recordings</h3>
        <ul className="remote-invite-list" aria-label="Recent recordings">
          {downloads.map((entry) => <li key={entry.id}>
            <span>{recordingLabel(entry)} · {entry.bytes_saved.toLocaleString()} bytes · {entry.frames_analysed.toLocaleString()} analysed frames
              {entry.analysis_status === 'failed' && ' · Live analysis ended early'}
              {studyOutcome(entry) && ' · ' + studyOutcome(entry)}
            </span>
            <a href={remoteRecordingUrl(entry.id)} download>Download {entry.recording_status === 'partial' ? 'partial ' : ''}recording</a>
          </li>)}
        </ul>
      </>}
    </section>
  )
}
