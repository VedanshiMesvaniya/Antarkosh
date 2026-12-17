import { useEffect, useRef } from 'react'
import { Outlet } from 'react-router-dom'
import { Loader2 } from 'lucide-react'
import Header from './Header.jsx'
import Sidebar from './Sidebar.jsx'
import Login from '../pages/Login.jsx'
import { useAppStore } from '../store/store.js'
import { useResolvedTheme } from '../utils/theme.js'

export function Layout() {
  const checkAuth = useAppStore((state) => state.checkAuth)
  const currentUser = useAppStore((state) => state.currentUser)
  const isAuthChecking = useAppStore((state) => state.isAuthChecking)
  const theme = useAppStore((state) => state.settings?.theme)
  const sidebarCollapsed = useAppStore((state) => state.sidebarCollapsed)
  const appliedTheme = useResolvedTheme(theme)
  const initialized = useRef(false)

  useEffect(() => {
    if (initialized.current) return
    initialized.current = true
    checkAuth()
  }, [checkAuth])

  useEffect(() => {
    if (typeof document === 'undefined') return
    document.documentElement.dataset.theme = appliedTheme.value
    document.documentElement.dataset.themeMode = appliedTheme.mode
    document.documentElement.style.colorScheme = appliedTheme.mode
  }, [appliedTheme])

  useEffect(() => {
    if (typeof window === 'undefined') return undefined

    const timers = new Map()
    const scrollIdleMs = 900

    const markScrolling = (event) => {
      const target = event.target === document ? document.documentElement : event.target
      if (!(target instanceof HTMLElement)) return

      if (target.dataset.scrolling !== 'true') {
        target.dataset.scrolling = 'true'
      }

      const prevTimer = timers.get(target)
      if (prevTimer !== undefined) {
        window.clearTimeout(prevTimer)
      }

      const nextTimer = window.setTimeout(() => {
        delete target.dataset.scrolling
        timers.delete(target)
      }, scrollIdleMs)

      timers.set(target, nextTimer)
    }

    window.addEventListener('scroll', markScrolling, { capture: true, passive: true })
    return () => {
      window.removeEventListener('scroll', markScrolling, { capture: true })
      for (const [el, timerId] of timers) {
        window.clearTimeout(timerId)
        delete el.dataset.scrolling
      }
      timers.clear()
    }
  }, [])

  if (isAuthChecking) {
    return (
      <div
        style={{
          minHeight: '100vh',
          width: '100vw',
          display: 'flex',
          flexDirection: 'column',
          alignItems: 'center',
          justifyContent: 'center',
          background: 'var(--canvas-bg, var(--color-bg))',
          gap: '12px',
          color: 'var(--color-text-muted)',
        }}
      >
        <Loader2 className="spin" size={32} style={{ color: 'var(--accent)' }} />
        <span style={{ fontSize: '14px', fontWeight: 500 }}>Loading workspace…</span>
      </div>
    )
  }

  if (!currentUser) {
    return <Login />
  }

  return (
    <div className="app-shell" data-sidebar-collapsed={sidebarCollapsed ? 'true' : 'false'}>
      <Sidebar />
      <main className="content">
        <Header />
        <div className="main-scroll scrollbar-auto">
          <div className="workspace">
            <Outlet />
          </div>
        </div>
      </main>
    </div>
  )
}
