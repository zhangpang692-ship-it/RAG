// MUST stay the FIRST static import: runs the settings-storage split
// migration before any store module is evaluated (ESM evaluates same-level
// imports depth-first in source order). See migrations/splitSettingsStorage.ts.
import '@/migrations/runSettingsStorageSplit'
import { HashRouter as Router, Routes, Route, Navigate, useNavigate } from 'react-router-dom'
import { useEffect } from 'react'
import { navigationService } from '@/services/navigation'
import {
  getSettingsMigrationError,
  wasHistoryDroppedDuringMigration
} from '@/migrations/splitSettingsStorage'
import { isGatewaySessionValid } from '@/api/manager'
import { toast, Toaster } from 'sonner'
import i18n from '@/i18n'
import ThemeProvider from '@/components/ThemeProvider'
import MigrationErrorScreen from '@/components/MigrationErrorScreen'
import WebUIAuthBoundary from '@/components/WebUIAuthBoundary'
import LoginPage from '@/features/LoginPage'
import GatewayWelcome from '@/features/gateway/GatewayWelcome'
import GatewayApp from '@/features/gateway/GatewayApp'

/**
 * The main-portal entry's OWN router (entry identity is the loaded HTML
 * product — main.html):
 *
 *   #/welcome  public welcome page; the unauthenticated default
 *   #/login    login page; on success navigate('/') lands back in THIS entry
 *   #/         the protected gateway app (知识库管理 / 用户管理 / 智能检索)
 *
 * Unknown hash routes fall back to this entry's own default page — never a
 * cross-entry jump. The gateway session (kc-session JWT from the Manager)
 * is separate from the backend auth store: the welcome page bridges it.
 */
const GatewayAppContent = () => {
  // Login state for THIS entry is the GATEWAY session (kc-session, Manager
  // realm) — NOT the backend auth store. The backend session only gates the
  // WebUIAuthBoundary's capability probe; mixing the two realms caused a
  // welcome<->app redirect loop (blank page under navigation throttling).
  const navigate = useNavigate()

  useEffect(() => {
    navigationService.setNavigate(navigate)
  }, [navigate])

  useEffect(() => {
    if (wasHistoryDroppedDuringMigration()) {
      toast.warning(i18n.t('migration.historyDropped'))
    }
  }, [])

  const fallback = isGatewaySessionValid() ? '/' : '/welcome'

  return (
    <Routes>
      <Route path="/welcome" element={<GatewayWelcome />} />
      <Route path="/login" element={<LoginPage autoActivateGuest={false} />} />
      <Route
        path="/"
        element={isGatewaySessionValid() ? <GatewayApp /> : <Navigate to="/welcome" replace />}
      />
      <Route path="*" element={<Navigate to={fallback} replace />} />
    </Routes>
  )
}

const MainAppRouter = () => {
  if (getSettingsMigrationError() != null) {
    return (
      <ThemeProvider>
        <MigrationErrorScreen />
      </ThemeProvider>
    )
  }
  return (
    <ThemeProvider>
      <Router>
        <WebUIAuthBoundary>
          <GatewayAppContent />
        </WebUIAuthBoundary>
        <Toaster position="bottom-center" theme="system" closeButton richColors />
      </Router>
    </ThemeProvider>
  )
}

export default MainAppRouter
