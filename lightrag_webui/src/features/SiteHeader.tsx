import { useState, useEffect } from 'react'
import Button from '@/components/ui/Button'
import { entryHomeHref } from '@/lib/pathPrefix'
import { SiteInfo, backendBaseUrl } from '@/lib/constants'
import AppSettings from '@/components/AppSettings'
import { TabsList, TabsTrigger } from '@/components/ui/Tabs'
import { useSettingsStore } from '@/stores/settings'
import { useMainSpaceStore } from '@/stores/mainSpace'
import { managerBaseUrl } from '@/api/manager'
import { useGatewayRoleStore } from '@/stores/gatewayRole'
import { useAuthStore, useBackendState } from '@/stores/state'
import { cn } from '@/lib/utils'
import { useTranslation } from 'react-i18next'
import { navigationService } from '@/services/navigation'
import { ZapIcon, LogOutIcon, BookOpenIcon } from 'lucide-react'
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/Tooltip'
import TouchDescriptionPopover from '@/components/ui/TouchDescriptionPopover'

interface NavigationTabProps {
  value: string
  currentTab: string
  children: React.ReactNode
}

function NavigationTab({ value, currentTab, children }: NavigationTabProps) {
  return (
    <TabsTrigger
      value={value}
      className={cn(
        'cursor-pointer px-2 py-1 transition-all',
        currentTab === value ? '!bg-emerald-400 !text-zinc-50' : 'hover:bg-background/60'
      )}
    >
      {children}
    </TabsTrigger>
  )
}

function TabsNavigation() {
  const currentTab = useSettingsStore.use.currentTab()
  const { t } = useTranslation()
  // The two gateway tabs belong to the deployment's MAIN space only: a
  // sub-space has no gateway to administrate, and its cross-space query
  // surface is the portal. Hidden when /health reports a named workspace.
  const isMainSpace = useMainSpaceStore((state) => state.isMainSpace)
  // They are admin surfaces as well: the gateway session's role decides.
  // The backend auth store's isGuestMode is a different realm — the gateway
  // session (kc-session) carries the role for this decision.
  const gatewayRole = useGatewayRoleStore((state) => state.role)

  const [roleProbed, setRoleProbed] = useState(false)
  const showGatewayTabs = isMainSpace && roleProbed && gatewayRole === 'admin'

  // Reconcile the gateway session role ONCE per mount: this header serves
  // both entries, so the probe is self-contained (the /main entry fills the
  // same store on its own mount).
  useEffect(() => {
    // 所有 setState 都在 promise 链内（react-hooks 规则禁止 effect 可达的同步 setState）。
    const session = localStorage.getItem('kc-session') || ''
    if (!session) {
      Promise.resolve().then(() => {
        useGatewayRoleStore.getState().setRole(null)
        setRoleProbed(true)
      })
      return
    }
    fetch(`${managerBaseUrl}/api/gateway/auth/me`, {
      headers: { Authorization: `Bearer ${session}` },
    })
      .then((r) => (r.ok ? r.json() : Promise.reject(new Error(String(r.status)))))
      .then((d) => {
        useGatewayRoleStore.getState().setRole(d.role === 'admin' ? 'admin' : 'user')
        setRoleProbed(true)
      })
      .catch(() => {
        useGatewayRoleStore.getState().setRole(null)
        setRoleProbed(true)
      })
  }, [])

  return (
    <div className="flex h-8 self-center">
      <TabsList className="h-full gap-2">
        <NavigationTab value="documents" currentTab={currentTab}>
          {t('header.documents')}
        </NavigationTab>
        <NavigationTab value="knowledge-graph" currentTab={currentTab}>
          {t('header.knowledgeGraph')}
        </NavigationTab>
        <NavigationTab value="retrieval" currentTab={currentTab}>
          {t('header.retrieval')}
        </NavigationTab>
        {showGatewayTabs && (
          <NavigationTab value="gateway-admin" currentTab={currentTab}>
            {t('header.gatewayAdmin')}
          </NavigationTab>
        )}
        {showGatewayTabs && (
          <NavigationTab value="gateway-query" currentTab={currentTab}>
            {t('header.gatewayQuery')}
          </NavigationTab>
        )}
      </TabsList>
    </div>
  )
}

export default function SiteHeader() {
  const { t } = useTranslation()
  const { isGuestMode, username, webuiTitle, webuiDescription } = useAuthStore()
  const theme = useSettingsStore.use.theme()
  // Tri-state on purpose — 'unknown' (no successful /health yet) hides the
  // entry point rather than guessing; see apiDocsCapability in stores/state.ts.
  const apiDocsCapability = useBackendState.use.apiDocsCapability()
  // /docs renders Swagger UI itself; the theme query param keeps it visually
  // consistent with the WebUI ('system' falls back to the OS preference).
  const apiDocsUrl = `${backendBaseUrl}/docs?theme=${theme === 'system' ? 'auto' : theme}`

  const handleLogout = () => {
    navigationService.navigateToUnauthenticated();
  }

  return (
    <header className="border-border/40 bg-background/95 supports-[backdrop-filter]:bg-background/60 sticky top-0 z-50 flex h-10 w-full border-b px-4 backdrop-blur">
      <div className="min-w-[200px] w-auto flex items-center">
        {/* Document-relative brand link: under HashRouter the pathname always
            names this entry, so this resolves back to THIS entry — never a
            cross-entry jump, under any proxy prefix or the dev server's
            file-per-entry layout (see entryHomeHref). */}
        <TooltipProvider>
          <Tooltip>
            <TooltipTrigger asChild>
              <a href={entryHomeHref(window.location.pathname)} className="flex items-center">
                <ZapIcon className="mr-2 size-4 text-emerald-400" aria-hidden="true" />
                <span className="font-bold md:inline-block">{webuiTitle || SiteInfo.name}</span>
              </a>
            </TooltipTrigger>
            {webuiDescription && (
              <TooltipContent side="bottom">
                {webuiDescription}
              </TooltipContent>
            )}
          </Tooltip>
        </TooltipProvider>
        <TouchDescriptionPopover description={webuiDescription} />
      </div>

      <div className="flex h-10 flex-1 items-center justify-center">
        <TabsNavigation />
        {isGuestMode && (
          <div className="ml-2 self-center px-2 py-1 text-xs bg-amber-100 text-amber-800 dark:bg-amber-900 dark:text-amber-200 rounded-md">
            {t('login.guestMode', 'Guest Mode')}
          </div>
        )}
      </div>

      <nav className="w-[200px] flex items-center justify-end">
        <div className="flex items-center gap-2">
          {apiDocsCapability === 'available' && (
            <Button variant="ghost" size="icon" side="bottom" tooltip={t('header.apiDocs')}>
              <a href={apiDocsUrl} target="_blank" rel="noopener noreferrer">
                <BookOpenIcon className="size-4" aria-hidden="true" />
              </a>
            </Button>
          )}
          <AppSettings />
          {!isGuestMode && (
            <Button
              variant="ghost"
              size="icon"
              side="bottom"
              tooltip={`${t('header.logout')} (${username})`}
              onClick={handleLogout}
            >
              <LogOutIcon className="size-4" aria-hidden="true" />
            </Button>
          )}
        </div>
      </nav>
    </header>
  )
}
