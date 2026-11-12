import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// Optional local test proxy. Without this environment variable, the existing
// API origin and Vite behavior remain unchanged. Use VITE_API_URL='' alongside
// this target when an isolated demo needs same-origin /api requests.
export default defineConfig({
  plugins: [react()],
  server: process.env.TRAFFIC_API_PROXY_TARGET ? {
    proxy: { '/api': { target: process.env.TRAFFIC_API_PROXY_TARGET, changeOrigin: true } },
  } : undefined,
})
