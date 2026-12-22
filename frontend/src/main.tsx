import React, { Activity, lazy, Suspense, useEffect, useLayoutEffect, useRef, useState } from 'react'
import ReactDOM from 'react-dom/client'
import { DashboardOperations } from './App'
import type { OperationsSection } from './App'
import PrototypeApp from './PrototypeApp'
import { ProfileComparison } from './ProfileComparison'
import { isStudioGateway } from './prototypeApi'
import { RemoteCapturePanel, isGuestCapturePath } from './RemoteCapturePanel'
import { StandaloneRecordingReview } from './StandaloneRecordingReview'
import { StudioInvitations } from './StudioInvitations'
import { FieldCameras } from './FieldCameras'
import { CameraWall } from './CameraWall'
import { isDesktopPane, paneFromUrl, paneUrl, type DesktopPane } from './desktopNavigation'
import './index.css'

const dashboardUrl = 'http://127.0.0.1:8000/'
const DesktopReview = lazy(() => import('./DesktopReview'))
const DesktopProjects = lazy(() => import('./DesktopProjects'))
const DesktopAccess = lazy(() => import('./DesktopAccess'))
const desktop = document.querySelector('meta[name="al-ain-desktop"][content="1"]')

const paneTitles: Record<DesktopPane, string> = {
  wall: 'Camera wall', field: 'Field controls', review: 'Review Studio',
  projects: 'Projects', access: 'Access and audit',
}

// One document per project. Activity preserves the visited pages' local state
// while disconnecting their effects and keyboard handlers when out of view.
function PrivateWorkspace() {
  const [pane, setPane] = useState<DesktopPane>(() => paneFromUrl(location.href, location.origin) ?? 'wall')
  const active = useRef(pane)
  const scroll = useRef(new Map<DesktopPane, number>())
  const [visited, setVisited] = useState<DesktopPane[]>([pane])
  const surface = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    const previous = history.scrollRestoration
    history.scrollRestoration = 'manual'
    function navigate(next: DesktopPane, push: boolean) {
      if (active.current === next) return
      scroll.current.set(active.current, window.scrollY)
      for (const dialog of document.querySelectorAll<HTMLDialogElement>('dialog[open]')) {
        dialog.close('workspace-switch')
      }
      document.querySelectorAll<HTMLMediaElement>('video, audio').forEach(media => media.pause())
      if (push) history.pushState(null, '', paneUrl(next))
      active.current = next
      setVisited(pages => pages.includes(next) ? pages : [...pages, next])
      setPane(next)
    }
    function fromHost(event: Event) {
      if (event instanceof CustomEvent && isDesktopPane(event.detail)) {
        event.preventDefault()
        navigate(event.detail, true)
      }
    }
    function fromHistory() {
      const next = paneFromUrl(location.href, location.origin)
      if (next) navigate(next, false)
    }
    function fromLink(event: MouseEvent) {
      if (event.defaultPrevented || event.button !== 0 || !(event.target instanceof Element)) return
      const link = event.target.closest<HTMLAnchorElement>('a[href]')
      if (!link || link.hasAttribute('download') || link.getAttribute('href')?.startsWith('#')) return
      const next = paneFromUrl(link.href, location.origin)
      if (next) {
        event.preventDefault()
        navigate(next, true)
      }
    }
    window.addEventListener('al-ain:navigate', fromHost)
    window.addEventListener('popstate', fromHistory)
    document.addEventListener('click', fromLink)
    return () => {
      window.removeEventListener('al-ain:navigate', fromHost)
      window.removeEventListener('popstate', fromHistory)
      document.removeEventListener('click', fromLink)
      history.scrollRestoration = previous
    }
  }, [])
  useLayoutEffect(() => {
    document.title = paneTitles[pane] + ' | Al Ain Traffic Study'
    surface.current?.focus({ preventScroll: true })
    window.scrollTo(0, scroll.current.get(pane) ?? 0)
  }, [pane])
  const [permissions, setPermissions] = useState<string[]>()
  useEffect(() => {
    let closed = false
    let timer = 0
    async function check() {
      let next: string[] = []
      try {
        const response = await fetch('/api/desktop/me', { cache: 'no-store', signal: AbortSignal.timeout(6000) })
        if (response.ok) {
          const user = await response.json()
          if (Array.isArray(user.permissions)) next = user.permissions
        }
      } catch { /* Fail closed while access cannot be confirmed. */ }
      if (!closed) {
        setPermissions(next)
        timer = window.setTimeout(check, 10000)
      }
    }
    void check()
    return () => { closed = true; clearTimeout(timer) }
  }, [])
  const loading = <p role="status">Opening the Windows workspace…</p>
  if (!permissions) return loading
  if (!permissions.includes('view') && pane !== 'access') return <main className="field-management">
    <h1>Workspace access unavailable</h1>
    <p>Check your Windows account or ask the workstation administrator to grant access.</p>
    <a href="/?workspace=access">Check account</a>
  </main>
  return <div key={permissions.join(',')} ref={surface} tabIndex={-1}
    className="desktop-workspace" aria-label={paneTitles[pane]} role="region">
    {visited.filter(page => page === 'access' || permissions.includes('view')).map(page => <Activity key={page} mode={page === pane ? 'visible' : 'hidden'}>
      <div data-desktop-active={page === pane} data-desktop-pane={page}>
        <Suspense fallback={loading}>
          {page === 'access' ? <DesktopAccess /> : page === 'projects' ? <DesktopProjects /> :
            page === 'review' ? <DesktopReview permissions={permissions} /> : page === 'field' ?
              <main className="field-management dashboard-operations ns-live-ops" data-workspace="field">
                <FieldCameras permissions={permissions} />
              </main> : <CameraWall desktop />}
        </Suspense>
      </div>
    </Activity>)}
  </div>
}

function LocalOperations() {
  const [section, setSection] = useState<OperationsSection>('live')
  const [showInvitations, setShowInvitations] = useState(false)
  return <main className="review-studio review-studio--local">
    <p className="review-studio__feedback" role="status">
      Recording import, saved runs, and Review Studio reports require a local Studio profile.
    </p>
    <DashboardOperations visible section={section} onSectionChange={setSection} />
    <details className="review-studio__visitor-setup" onToggle={(event) => setShowInvitations(event.currentTarget.open)}>
      <summary>Browser camera invitations</summary>
      <StudioInvitations visible={showInvitations} onOpenRegistry={() => setSection('registry')} />
    </details>
  </main>
}

const operations = document.querySelector('meta[name="al-ain-local-operations"][content="1"]')
const workspace = window.location.pathname === '/' && (operations || isStudioGateway())
  ? new URLSearchParams(window.location.search).get('workspace') : null

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    {isGuestCapturePath() ? <RemoteCapturePanel /> :
      desktop ? <PrivateWorkspace /> :
      workspace === 'wall' ? <CameraWall /> :
      workspace === 'field' ? (
        <main className="field-management dashboard-operations ns-live-ops" data-workspace="field">
          <FieldCameras />
        </main>
      ) : isStudioGateway() ? (
      window.location.pathname === '/recording-review' ? <StandaloneRecordingReview /> :
        <PrototypeApp VisitorInvitations={StudioInvitations} Operations={DashboardOperations} Comparison={ProfileComparison} />
    ) : operations ? <LocalOperations /> : (
      <main className="shell">
        <h1>Al Ain Traffic Data Collection</h1>
        <p>Run <strong>Start Al Ain Dashboard</strong> in VS Code, then <a href={dashboardUrl}>open the dashboard</a>.</p>
      </main>
    )}
  </React.StrictMode>,
)
