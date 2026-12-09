import React, { useState } from 'react'
import ReactDOM from 'react-dom/client'
import { DashboardOperations } from './App'
import type { OperationsSection } from './App'
import PrototypeApp from './PrototypeApp'
import { isStudioGateway } from './prototypeApi'
import { RemoteCapturePanel, isGuestCapturePath } from './RemoteCapturePanel'
import { StandaloneRecordingReview } from './StandaloneRecordingReview'
import { StudioInvitations } from './StudioInvitations'
import './index.css'

const dashboardUrl = 'http://127.0.0.1:8000/'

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

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    {isGuestCapturePath() ? <RemoteCapturePanel /> : isStudioGateway() ? (
      window.location.pathname === '/recording-review' ? <StandaloneRecordingReview /> :
        <PrototypeApp VisitorInvitations={StudioInvitations} Operations={DashboardOperations} />
    ) : document.querySelector('meta[name="al-ain-local-operations"][content="1"]') ? <LocalOperations /> : (
      <main className="shell">
        <h1>Al Ain Traffic Data Collection</h1>
        <p>Run <strong>Start Al Ain Dashboard</strong> in VS Code, then <a href={dashboardUrl}>open the dashboard</a>.</p>
      </main>
    )}
  </React.StrictMode>,
)
