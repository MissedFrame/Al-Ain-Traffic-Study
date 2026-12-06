import React from 'react'
import ReactDOM from 'react-dom/client'
import { DashboardOperations } from './App'
import PrototypeApp from './PrototypeApp'
import { isStudioGateway } from './prototypeApi'
import { RemoteCapturePanel, isGuestCapturePath } from './RemoteCapturePanel'
import { StandaloneRecordingReview } from './StandaloneRecordingReview'
import { StudioInvitations } from './StudioInvitations'
import './index.css'

const dashboardUrl = 'http://127.0.0.1:8000/'

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    {isGuestCapturePath() ? <RemoteCapturePanel /> : isStudioGateway() ? (
      window.location.pathname === '/recording-review' ? <StandaloneRecordingReview /> :
        <PrototypeApp VisitorInvitations={StudioInvitations} Operations={DashboardOperations} />
    ) : (
      <main className="shell">
        <h1>Al Ain Traffic Data Collection</h1>
        <p>Run <strong>Start Al Ain Dashboard</strong> in VS Code, then <a href={dashboardUrl}>open the dashboard</a>.</p>
      </main>
    )}
  </React.StrictMode>,
)
