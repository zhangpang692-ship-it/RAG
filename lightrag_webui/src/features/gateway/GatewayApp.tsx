import { useCallback, useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { useTranslation } from 'react-i18next'
import { ZapIcon, LogOutIcon } from 'lucide-react'
import { Tabs, TabsList } from '@/components/ui/Tabs'
import Button from '@/components/ui/Button'
import ErrorBoundary from '@/components/ErrorBoundary'
import { entryHomeHref } from '@/lib/pathPrefix'
import { SiteInfo } from '@/lib/constants'
import GatewayQueryView from './GatewayQueryView'
import GatewayManagerView from './GatewayManagerView'
import GatewaySpacesView from './GatewaySpacesView'
import GatewayMcpView from './GatewayMcpView'
import { getGatewaySessionUser, isGatewaySessionValid, resetGatewaySessionCache } from '@/api/manager'
import { useGatewayRoleStore } from '@/stores/gatewayRole'
import type { SessionUser } from '@/api/manager'

type GatewayTab = 'spaces' | 'users' | 'retrieval' | 'mcp'

/**
 * The main-portal entry's app shell (login required). Four tabs:
 *
 * - 知识库管理 (admin only): space cards with start/stop/create/delete
 * - 用户管理 (admin only): accounts, API-key grant assignment
 * - 智能检索 (everyone): cross-space retrieval over the authorized graphs
 * - MCP 服务 (everyone): connection info + tool list for external AI clients
 *
 * Identity is the gateway session JWT (Manager realm, kc-session), verified
 * against /api/gateway/auth/me on mount. The backend auth store only gates
 * the route — role and display name come from the gateway session.
 */
export default function GatewayApp() {
  const { t } = useTranslation()
  const navigate = useNavigate()
  const [sessionUser, setSessionUser] = useState<SessionUser | null>(null)
  const [checking, setChecking] = useState(true)
  const [tab, setTab] = useState<GatewayTab>('spaces')
  // 懒挂载：首次激活过的 Tab 集合。默认 Tab 在 session 校验完成时标记。
  const [visited, setVisited] = useState<ReadonlySet<GatewayTab>>(new Set())

  // Session reconciliation: an expired/revoked gateway session drops the user
  // back to the login page (login.html in the same entry).
  useEffect(() => {
    if (!isGatewaySessionValid()) {
      // 会话不存在 → 欢迎页（内嵌路由，非 hard navigation）。
      navigate('/welcome', { replace: true })
      return
    }
    getGatewaySessionUser()
      .then((u) => {
        setSessionUser(u)
        // SiteHeader 也读这个 role 决定网关 Tab 可见性。
        useGatewayRoleStore.getState().setRole(u.role)
        setChecking(false)
        // 两种角色默认都落在第一个 Tab（知识库列表）。
        setTab('spaces')
        setVisited((prev) => (prev.has('spaces') ? prev : new Set(prev).add('spaces')))
      })
      .catch(() => {
        // 会话过期/被吊销 → 清掉并回欢迎页。缓存一并清（登录成功后
        // 全页导航会重置模块状态，这里防的是未刷新的会话内重试）。
        localStorage.removeItem('kc-session')
        resetGatewaySessionCache()
        navigate('/welcome', { replace: true })
      })
  }, [navigate])

  const handleTabChange = useCallback((next: string) => {
    setTab(next as GatewayTab)
    setVisited((prev) =>
      prev.has(next as GatewayTab) ? prev : new Set(prev).add(next as GatewayTab)
    )
  }, [])

  const handleLogout = () => {
    localStorage.removeItem('kc-session')
    resetGatewaySessionCache()
    useGatewayRoleStore.getState().setRole(null)
    navigate('/welcome', { replace: true })
  }

  if (checking) {
    return (
      <div className="flex h-screen w-screen items-center justify-center">
        <div className="text-center text-sm text-muted-foreground">
          {t('gatewayApp.checkingSession', 'Checking session…')}
        </div>
      </div>
    )
  }

  if (!sessionUser) return null

  const isAdmin = sessionUser.role === 'admin'

  // user 角色少一个管理 Tab；MCP 服务是信息展示，两种角色都可见
  const tabs: Array<{ id: GatewayTab; label: string }> = isAdmin
    ? [
      { id: 'spaces', label: t('gatewayApp.tabSpaces', '知识库管理') },
      { id: 'users', label: t('gatewayApp.tabUsers', '用户管理') },
      { id: 'retrieval', label: t('gatewayApp.tabRetrieval', '智能检索') },
      { id: 'mcp', label: t('gatewayApp.tabMcp', 'MCP 服务') }
    ]
    : [
      { id: 'spaces', label: t('gatewayApp.tabMySpaces', '我的知识库') },
      { id: 'retrieval', label: t('gatewayApp.tabRetrieval', '智能检索') },
      { id: 'mcp', label: t('gatewayApp.tabMcp', 'MCP 服务') }
    ]

  return (
    <div className="flex h-dvh w-screen flex-col overflow-hidden">
      <header className="border-border/40 bg-background/95 supports-[backdrop-filter]:bg-background/60 sticky top-0 z-50 flex h-10 w-full shrink-0 border-b px-4 backdrop-blur">
        <div className="flex min-w-[200px] w-auto items-center">
          <a href={entryHomeHref(window.location.pathname)} className="flex items-center">
            <ZapIcon className="mr-2 size-4 text-emerald-400" aria-hidden="true" />
            <span className="font-bold md:inline-block">{SiteInfo.name}</span>
          </a>
        </div>
        <div className="flex h-10 flex-1 items-center justify-center">
          <Tabs value={tab} onValueChange={handleTabChange}>
            <TabsList className="h-8 gap-2">
              {tabs.map((tb) => (
                <Button
                  key={tb.id}
                  type="button"
                  variant="ghost"
                  className={
                    tab === tb.id
                      ? '!bg-emerald-400 !text-zinc-50'
                      : 'hover:bg-background/60'
                  }
                  onClick={() => handleTabChange(tb.id)}
                >
                  {tb.label}
                </Button>
              ))}
            </TabsList>
          </Tabs>
        </div>
        <nav className="flex w-[200px] items-center justify-end">
          <span className="mr-2 text-xs text-muted-foreground">
            {sessionUser.display_name}
            <span className="ml-1 rounded bg-muted px-1 py-0.5 text-[10px] uppercase">
              {sessionUser.role}
            </span>
          </span>
          <Button
            variant="ghost"
            size="icon"
            side="bottom"
            tooltip={t('gatewayApp.logout', 'Sign out')}
            onClick={handleLogout}
          >
            <LogOutIcon className="size-4" aria-hidden="true" />
          </Button>
        </nav>
      </header>

      <main className="relative flex min-h-0 grow flex-col overflow-hidden">
        {/* 懒挂载 + 显隐保留：每个 Tab 首次激活才 mount（首屏只挂当前 Tab，
            其余 Tab 的请求不发出、组件不构建），之后切走仅 CSS 隐藏、
            状态保留（检索草稿、滚动位置不丢）。visitedRef 由 handleTabChange
            维护；默认 Tab 在 session 校验完成后已被标记。 */}
        <div
          className={`absolute inset-0 overflow-auto ${tab === 'spaces' ? 'block' : 'hidden'}`}
        >
          {visited.has('spaces') && (
            <ErrorBoundary>
              {isAdmin ? (
                <GatewaySpacesView />
              ) : (
                <GatewaySpacesView readOnly />
              )}
            </ErrorBoundary>
          )}
        </div>
        {isAdmin && (
          <div
            className={`absolute inset-0 overflow-auto ${tab === 'users' ? 'block' : 'hidden'}`}
          >
            {visited.has('users') && (
              <ErrorBoundary>
                <GatewayManagerView />
              </ErrorBoundary>
            )}
          </div>
        )}
        <div
          className={`absolute inset-0 flex overflow-hidden ${tab === 'retrieval' ? 'flex' : 'hidden'}`}
        >
          {visited.has('retrieval') && (
            <ErrorBoundary>
              <GatewayQueryView />
            </ErrorBoundary>
          )}
        </div>
        <div
          className={`absolute inset-0 overflow-auto ${tab === 'mcp' ? 'block' : 'hidden'}`}
        >
          {visited.has('mcp') && (
            <ErrorBoundary>
              <GatewayMcpView />
            </ErrorBoundary>
          )}
        </div>
      </main>
    </div>
  )
}
