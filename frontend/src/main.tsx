import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './App'
import PrototypeApp from './PrototypeApp'
import './index.css'

const Page = window.location.pathname === '/prototype' || window.location.pathname === '/prototype/' ? PrototypeApp : App

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <Page />
  </React.StrictMode>,
)
