import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// API prefixes the SPA talks to. In `npm run dev` these are proxied to the
// running FastAPI container so the browser stays same-origin and no CORS
// middleware has to be added to the API for development convenience.
const API_PREFIXES = [
  '/health', '/status', '/config', '/scan', '/ledger', '/approvals',
  '/legal', '/tax', '/cycles', '/cycle', '/killswitch', '/admin',
]

// Point at the dev stack (8001) or the prod stack (8000).
const TARGET = process.env.VITE_API_TARGET ?? 'http://localhost:8001'

export default defineConfig({
  plugins: [react()],
  // Served by FastAPI under /ui, so asset URLs must be prefixed to match.
  base: '/ui/',
  build: {
    // Built straight into the package FastAPI serves from. Gitignored — the
    // Docker image builds it in a separate node stage.
    outDir: '../app/static',
    emptyOutDir: true,
  },
  server: {
    port: 5173,
    proxy: Object.fromEntries(
      API_PREFIXES.map((p) => [p, { target: TARGET, changeOrigin: true }]),
    ),
  },
})
