import { useQuerySession } from '@/features/retrieval/useQuerySession'
import MessageList from '@/features/retrieval/MessageList'
import QueryComposer from '@/features/retrieval/QueryComposer'
import { prepareQueryInput, SUPPORTED_QUERY_MODES } from '@/features/retrieval/queryInput'
import { createRetrievalHistoryStore } from '@/stores/retrievalHistory'
import { useTranslation } from 'react-i18next'
import { useCallback, useEffect, useState } from 'react'
import { KeyRoundIcon } from 'lucide-react'
import { toast } from 'sonner'
import Button from '@/components/ui/Button'
import GatewayKeyDialog from './GatewayKeyDialog'
import type { QuerySettings as QuerySettingsSnapshot } from '@/stores/querySettings'
import QuerySettingsComponent from '@/components/retrieval/QuerySettings'
import { gatewayMyGrants, getStoredSession, managerBaseUrl } from '@/api/manager'

// The portal entry's own history store (session-scoped persistence under a
// gateway-specific key, mirroring the admin/workspace entries' per-entry
// stores — useQuerySession is history-store-injected by design).
const gatewayHistoryStore = createRetrievalHistoryStore('kc-gateway-retrieval-history')

/**
 * Cross-space retrieval view for the main-portal entry.
 *
 * Reuses the SAME session state machine, message list, composer and
 * serializer as the single-space WebUI. The ONLY difference is where the
 * stream comes from: useQuerySession calls queryTextStream, which we point
 * at the Manager gateway's /api/gateway/query/stream via a temporary module
 * hook (setGatewayStreamEndpoint) for the duration of this view's submits —
 * the gateway speaks the same NDJSON protocol, fans each question out to
 * every authorized knowledge graph, and auth is the user's gateway API key.
 */
export default function GatewayQueryView() {
  const { t } = useTranslation()
  const [keyDialogOpen, setKeyDialogOpen] = useState(false)
  // 授权空间清单（登录账号 grants，来自 /api/gateway/my/grants —— 会话域）
  // + 本次检索勾选的数据源。检索身份 = 登录会话；API 密钥只是 MCP/程序化
  // 凭证，与这里的权限清单无关。
  const [authorizedWorkspaces, setAuthorizedWorkspaces] = useState<string[]>([])
  const [workspaceMeta, setWorkspaceMeta] = useState<
    Record<string, { name: string; display: string }>
  >({})
  const [selectedWorkspaces, setSelectedWorkspaces] = useState<string[]>([])

  const getQuerySettingsSnapshot = useCallback((): QuerySettingsSnapshot => {
    // Read the SHARED query-settings store: the single-space WebUI's settings
    // panel and the portal edits write the same localStorage envelope, so
    // both surfaces always agree. No clamping — the gateway forwards every
    // field to all authorized spaces.
    const stored = localStorage.getItem('lightrag::query-settings-storage')
    let settings: Partial<QuerySettingsSnapshot> = {}
    try {
      if (stored) {
        const env = JSON.parse(stored)
        settings = env.state?.querySettings ?? {}
      }
    } catch {
      /* defaults */
    }
    return {
      mode: 'mix',
      top_k: 40,
      chunk_top_k: 20,
      max_entity_tokens: 6000,
      max_relation_tokens: 8000,
      max_total_tokens: 30000,
      response_type: 'Multiple Paragraphs',
      only_need_context: false,
      only_need_prompt: false,
      stream: true,
      history_turns: 0,
      user_prompt: '',
      disable_user_prompt_prefix: false,
      enable_rerank: true,
      ...settings
    } as QuerySettingsSnapshot
  }, [])

  // 登录账号的授权清单（会话域 /api/gateway/my/grants）：数据源 = 会话身份
  // 的 grants。密钥对话框开合不再触发重读 —— 它只管理 MCP 凭证，与检索
  // 权限无关。
  useEffect(() => {
    void Promise.resolve()
      .then(() => gatewayMyGrants())
      .then((d) => {
        setAuthorizedWorkspaces(d.workspaces)
        setSelectedWorkspaces(d.workspaces) // 默认全选
        const meta: Record<string, { name: string; display: string }> = {}
        for (const item of d.workspaces_detail || []) {
          meta[item.workspace] = { name: item.name, display: item.display }
        }
        setWorkspaceMeta(meta)
      })
      .catch(() => {})
  }, [])

  const session = useQuerySession({
    historyStore: gatewayHistoryStore,
    getQuerySettingsSnapshot,
    onQueryError: (message: string) => console.error('[gateway-query]', message)
  })

  const handleSend = useCallback(
    (input: string): string | null => {
      const prepared = prepareQueryInput(input, getQuerySettingsSnapshot().mode)
      if (!prepared.ok) {
        return t(`retrievePanel.retrieval.${prepared.error}`, {
          modes: SUPPORTED_QUERY_MODES.join(', ')
        })
      }
      // Point the shared stream client at the gateway for this submit: the
      // endpoint override rides the module-level hook, the session machine
      // stays untouched.
      // 数据源子集：全部授权空间时不传 filter（后端默认即全量）。
      if (selectedWorkspaces.length === 0) {
        toast.error(t('gatewayQuery.dsEmptyWarn', '未选择任何知识库 — 请至少勾选一个，否则无法检索。'))
        return null
      }
      const isSubset =
        selectedWorkspaces.length > 0 &&
        selectedWorkspaces.length < authorizedWorkspaces.length
      setGatewayStreamOverrideForNextSubmit(isSubset ? selectedWorkspaces : null)
      void session.submitQuery(prepared.query, {
        modeOverride: prepared.modeOverride,
        displayedInput: input
      })
      return null
    },
    [session, t, selectedWorkspaces, authorizedWorkspaces]
  )

  return (
    <div className="flex size-full gap-2 overflow-hidden px-2 pt-2 pb-2 md:gap-4 md:px-4 md:pb-4 md:pt-4">
      {/* 左列：跨空间提示 + 消息 + composer（对齐 RetrievalView 布局） */}
      <div className="flex grow flex-col gap-4 overflow-hidden">
        <div className="text-muted-foreground flex items-center justify-between px-2 text-xs">
          <span>
            {t(
              'gatewayQuery.scope',
              '一次提问，同时检索你被授权的所有知识库（右侧参数对所有知识库生效）'
            )}
          </span>
          <span className="inline-flex items-center gap-2">
            <span className="inline-flex items-center gap-1 text-emerald-600">
              <span className="inline-block size-1.5 rounded-full bg-emerald-500" />
              {t('gatewayQuery.sessionScope', '按登录账号授权检索')}
            </span>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              onClick={() => setKeyDialogOpen(true)}
            >
              <KeyRoundIcon className="mr-1 size-3.5" />
              {t('gatewayQuery.mcpKey', 'MCP 密钥')}
            </Button>
          </span>
        </div>
        {/* 数据源选择：从授权空间中勾选本次检索的范围（默认全部） */}
        <div className="mx-2 rounded-lg border bg-card/60 px-3 py-2 text-xs">
          <div className="mb-1.5 flex items-center justify-between">
            <span className="font-medium">
              {t('gatewayQuery.dataSourceTitle', '数据源（本次检索的知识库）')}
            </span>
            <span className="flex gap-2">
              <button
                className="hover:text-emerald-600"
                onClick={() => setSelectedWorkspaces(authorizedWorkspaces)}
              >
                {t('gatewayQuery.dsAll', '全部')}
              </button>
              <button
                className="hover:text-emerald-600"
                onClick={() => setSelectedWorkspaces([])}
              >
                {t('gatewayQuery.dsNone', '清空')}
              </button>
            </span>
          </div>
          <div className="flex flex-wrap gap-x-4 gap-y-1">
            {authorizedWorkspaces.length === 0 ? (
              <span className="text-muted-foreground">
                {t('gatewayQuery.dsLoading', '（加载授权清单…）')}
              </span>
            ) : (
              authorizedWorkspaces.map((ws) => {
                const meta = workspaceMeta[ws]
                const label = meta?.display || (ws === '' ? '主空间' : ws)
                const id = meta?.name || ws
                return (
                  <label key={ws} className="inline-flex cursor-pointer items-center gap-1.5">
                    <input
                      type="checkbox"
                      className="accent-emerald-600"
                      checked={selectedWorkspaces.includes(ws)}
                      onChange={(e) =>
                        setSelectedWorkspaces((prev) =>
                          e.target.checked
                            ? [...new Set([...prev, ws])]
                            : prev.filter((w) => w !== ws)
                        )
                      }
                    />
                    {label}
                    <span className="text-muted-foreground text-[10px]">({id})</span>
                  </label>
                )
              })
            )}
          </div>
          {selectedWorkspaces.length === 0 && authorizedWorkspaces.length > 0 && (
            <div className="mt-1 text-amber-600">
              {t('gatewayQuery.dsEmptyWarn', '未选择任何知识库 — 请至少勾选一个，否则无法检索。')}
            </div>
          )}
        </div>
        <MessageList
          messages={session.messages}
          isLoading={session.isLoading}
          queryProgress={session.queryProgress}
          isActive={true}
          emptyState={
            <div className="text-center text-sm text-muted-foreground">
              {t('gatewayQuery.startPrompt', '输入问题开始检索 — 将同时搜索你被授权的所有知识库')}
            </div>
          }
        />
        <QueryComposer
          isLoading={session.isLoading}
          stopDisabled={session.stopDisabled}
          onSend={handleSend}
          onStop={session.handleStop}
          onClear={session.clearMessages}
        />
      </div>
      {/* 右侧参数侧栏：与主 WebUI 完全相同的 QuerySettings 组件 */}
      <QuerySettingsComponent />
      <GatewayKeyDialog open={keyDialogOpen} onOpenChange={setKeyDialogOpen} />
    </div>
  )
}

// ---------------------------------------------------------------------------
// Gateway stream redirection
//
// queryTextStream (api/lightrag.ts) posts to `${backendBaseUrl}/query/stream`
// with the backend's auth header. For the gateway we need the Manager URL and
// the user's gateway API key instead. Rather than duplicating the whole
// NDJSON state machine, we install a one-shot fetch wrapper scoped to the
// gateway URL before each submit and remove it after — the session calls
// queryTextStream normally, the wrapper transparently rewrites the request.
// ---------------------------------------------------------------------------

let gatewayHookInstalled = false

function setGatewayStreamOverrideForNextSubmit(workspaceFilter: string[] | null): void {
  // Auth = the LOGGED-IN session's JWT (Authorization Bearer). The backend
  // resolver prefers the session realm; X-API-Key remains the MCP path only.
  // No gateway API key is read or sent from the browser here.
  const session = getStoredSession()
  const streamUrl = `${managerBaseUrl}/api/gateway/query/stream`

  if (gatewayHookInstalled) return
  gatewayHookInstalled = true

  const originalFetch = window.fetch
  const wrappedFetch = async (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
    const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
    if (typeof url === 'string' && url.includes('/query/stream') && !url.includes(managerBaseUrl)) {
      // Rewrite backend stream requests to the gateway while the hook is up,
      // swapping the auth header for the session JWT and injecting the
      // workspace filter into the JSON body (data-source subset).
      const headers = new Headers(init?.headers ?? {})
      headers.set('Authorization', `Bearer ${session}`)
      headers.delete('X-API-Key')
      let body = init?.body
      if (workspaceFilter && typeof body === 'string') {
        try {
          const parsed = JSON.parse(body)
          parsed.workspace_filter = workspaceFilter
          body = JSON.stringify(parsed)
        } catch {
          /* leave body untouched */
        }
      }
      try {
        const resp = await originalFetch(streamUrl, { ...init, headers, body })
        return resp
      } finally {
        // One submit = one stream; unhook after the response lands.
        window.fetch = originalFetch
        gatewayHookInstalled = false
      }
    }
    return originalFetch(input, init)
  }
  // preconnect is part of the fetch type signature (never called here).
  wrappedFetch.preconnect = (() => {}) as typeof window.fetch.preconnect
  window.fetch = wrappedFetch as typeof window.fetch
}
