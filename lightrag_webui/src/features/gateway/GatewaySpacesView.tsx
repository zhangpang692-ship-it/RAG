import { useCallback, useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'
import { RefreshCwIcon } from 'lucide-react'

import Button from '@/components/ui/Button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle
} from '@/components/ui/Dialog'
import { managerBaseUrl, getStoredSession, gatewayMyGrants } from '@/api/manager'
import { errorMessage } from '@/lib/utils'

type SpaceStats = {
  all?: number
  processed?: number
  failed?: number
}

type SpaceInfo = {
  name: string
  display: string
  port: number
  url: string
  workspace: string
  protected: boolean
  running: boolean
  /** Backend-computed state: online | starting | stopped | empty. Falls back
   * to the legacy running/health inference for an older Manager. */
  state?: 'online' | 'starting' | 'stopped' | 'empty'
  pid?: number | null
  health?: { status?: string; webui_title?: string; core_version?: string } | null
  docs?: SpaceStats | null
  graph_nodes?: number | null
}

/**
 * 知识库管理 tab (GatewayApp).
 *
 * - admin: full management (create / start / stop / delete / rename) via the
 *   Manager API, same surface the old portal.html drove.
 * - user (readOnly): only the spaces the account's grant lists, read-only
 *   cards with an 进入 link — grants come from the gateway session's
 *   /api/gateway/whoami (the account-level workspaces).
 */
export default function GatewaySpacesView({ readOnly = false }: { readOnly?: boolean }) {
  const { t } = useTranslation()
  const [spaces, setSpaces] = useState<SpaceInfo[]>([])
  const [loading, setLoading] = useState(true)
  const [managerUp, setManagerUp] = useState(false)
  const [granted, setGranted] = useState<Set<string> | null>(null)
  const [createOpen, setCreateOpen] = useState(false)
  const [newName, setNewName] = useState('')
  const [newDisplay, setNewDisplay] = useState('')
  const [busy, setBusy] = useState<string | null>(null)

  const adminHeaders = useCallback((): Record<string, string> => {
    // 管理操作需要 Manager 管理密钥；登录会话（kc-session）对管理端点也有效
    // （后端 session JWT role=admin 亦通过 require_admin_key）。这里把两者都带上：
    // session 走 Authorization，管理密钥走 X-API-Key（未配置管理密钥时由 session 生效）。
    const headers: Record<string, string> = { 'Content-Type': 'application/json' }
    const session = getStoredSession()
    if (session) headers['Authorization'] = `Bearer ${session}`
    return headers
  }, [])

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const resp = await fetch(`${managerBaseUrl}/api/spaces`, { headers: adminHeaders() })
      if (resp.status === 401) throw new Error('登录已过期，请重新登录')
      const body = await resp.json()
      if (!resp.ok) throw new Error(body.detail || `HTTP ${resp.status}`)
      setSpaces(body.spaces)
      setManagerUp(true)
    } catch (e) {
      setManagerUp(false)
      toast.error(t('gatewaySpaces.loadFailed', { error: errorMessage(e) }))
    }
    setLoading(false)
  }, [adminHeaders, t])

  // 用户的授权清单（跨空间可见性）：来自 /api/gateway/my/grants（会话域，
  // 按登录账号；与 localStorage 里的 MCP 密钥无关）。
  useEffect(() => {
    if (readOnly) {
      void Promise.resolve()
        .then(() => gatewayMyGrants())
        .then((d) => {
          if (d?.workspaces) setGranted(new Set(d.workspaces))
        })
        .catch(() => {})
    }
  }, [readOnly])

  useEffect(() => {
    // load() 的 setState 全在其 promise 链内（react-hooks 规则要求）。
    Promise.resolve().then(() => load())
  }, [load])

  // 可见性：admin 全量；普通用户只看授权的空间（''=主空间）
  const visibleSpaces = spaces.filter((s) => {
    if (readOnly) {
      const ws = s.workspace || (s.name === 'main' ? '' : s.name)
      return granted?.has(ws) ?? false
    }
    return true
  })

  const handleStart = async (name: string) => {
    setBusy(name)
    try {
      const resp = await fetch(`${managerBaseUrl}/api/spaces/${name}/start`, {
        method: 'POST',
        headers: adminHeaders()
      })
      const body = await resp.json().catch(() => ({}))
      if (!resp.ok) throw new Error(body.detail || `HTTP ${resp.status}`)
      toast(`${name} 启动中，约需 30 秒…`)
      // 轮询到在线
      for (let i = 0; i < 30; i++) {
        await new Promise((r) => setTimeout(r, 3000))
        try {
          const check = await fetch(`${managerBaseUrl}/api/spaces`)
          const data = await check.json()
          const found = (data.spaces as SpaceInfo[]).find((s) => s.name === name)
          if (found?.health?.status === 'healthy') {
            toast(`${name} 已就绪`)
            break
          }
          setSpaces(data.spaces)
        } catch {
          /* keep polling */
        }
      }
    } catch (e) {
      toast.error(t('gatewaySpaces.opFailed', { error: errorMessage(e) }))
    }
    setBusy(null)
    void load()
  }

  const handleStop = async (name: string) => {
    setBusy(name)
    try {
      const resp = await fetch(`${managerBaseUrl}/api/spaces/${name}/stop`, {
        method: 'POST',
        headers: adminHeaders()
      })
      if (!resp.ok) {
        const body = await resp.json().catch(() => ({}))
        throw new Error(body.detail || `HTTP ${resp.status}`)
      }
      toast(`${name} 已停止`)
    } catch (e) {
      toast.error(t('gatewaySpaces.opFailed', { error: errorMessage(e) }))
    }
    setBusy(null)
    void load()
  }

  const handleDelete = async (s: SpaceInfo) => {
    if (!confirm(`删除知识库「${s.display}」？将永久删除该空间的全部数据，不可恢复。`)) return
    setBusy(s.name)
    try {
      const resp = await fetch(`${managerBaseUrl}/api/spaces/${s.name}/delete`, {
        method: 'POST',
        headers: adminHeaders(),
        body: JSON.stringify({ confirm: s.name })
      })
      if (!resp.ok) {
        const body = await resp.json().catch(() => ({}))
        throw new Error(body.detail || `HTTP ${resp.status}`)
      }
      toast(`知识库 ${s.name} 已删除`)
    } catch (e) {
      toast.error(t('gatewaySpaces.opFailed', { error: errorMessage(e) }))
    }
    setBusy(null)
    void load()
  }

  const handleCreate = async () => {
    const name = newName.trim()
    if (!name) return
    setBusy(name)
    try {
      const resp = await fetch(`${managerBaseUrl}/api/spaces`, {
        method: 'POST',
        headers: adminHeaders(),
        body: JSON.stringify({ name, display: newDisplay.trim() || undefined })
      })
      const body = await resp.json().catch(() => ({}))
      if (!resp.ok) throw new Error(body.detail || `HTTP ${resp.status}`)
      toast(`知识库 ${name} 已创建，启动中…`)
      setCreateOpen(false)
      setNewName('')
      setNewDisplay('')
      await fetch(`${managerBaseUrl}/api/spaces/${name}/start`, {
        method: 'POST',
        headers: adminHeaders()
      })
    } catch (e) {
      toast.error(t('gatewaySpaces.opFailed', { error: errorMessage(e) }))
    }
    setBusy(null)
    void load()
  }

  const canManage = managerUp && !readOnly && !busy

  return (
    <div className="mx-auto w-full max-w-5xl p-4">
      <div className="mb-4 flex items-center justify-between">
        <p className="text-muted-foreground text-sm">
          {readOnly
            ? t('gatewaySpaces.readOnlySubtitle', '以下是你被授权访问的知识库')
            : t('gatewaySpaces.subtitle', '各知识库空间数据相互独立 · 文档 / 图谱 / 检索按项目隔离')}
        </p>
        <div className="flex gap-2">
          {!readOnly && (
            <Button type="button" size="sm" onClick={() => setCreateOpen(true)}>
              ＋ {t('gatewaySpaces.create', '新建知识库')}
            </Button>
          )}
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => void load()}
            tooltip={t('gatewaySpaces.refresh', '刷新')}
          >
            <RefreshCwIcon className="mr-1 size-4" />
            {t('gatewaySpaces.refresh', '刷新')}
          </Button>
        </div>
      </div>

      {!managerUp && (
        <div className="mb-4 rounded-lg border border-amber-300 bg-amber-50 p-3 text-sm text-amber-800 dark:bg-amber-950 dark:text-amber-200">
          {t('gatewaySpaces.managerDown', '管理服务未启动 — 启动方式：deploy\\start-manager.cmd')}
        </div>
      )}

      {loading ? (
        <div className="gw-empty">加载中…</div>
      ) : visibleSpaces.length === 0 ? (
        <div className="gw-empty">
          {readOnly
            ? t('gatewaySpaces.noGrants', '你还没有被授权任何知识库 — 请联系管理员为你分配访问权限。')
            : t('gatewaySpaces.noSpaces', '还没有知识库。')}
        </div>
      ) : (
        <div className="grid grid-cols-[repeat(auto-fill,minmax(250px,1fr))] gap-4">
          {visibleSpaces.map((s) => {
            // Backend-computed state when available; legacy inference only for
            // an older Manager that predates the `state` field.
            const state =
              s.state ??
              (s.health?.status === 'healthy' ? 'online' : s.running ? 'starting' : s.docs ? 'stopped' : 'empty')
            const online = state === 'online'
            const stats = s.docs
            return (
              <div
                key={s.name}
                className="bg-card flex flex-col gap-2.5 rounded-xl border p-4 shadow-sm transition-shadow hover:shadow-md"
              >
                <div className="flex items-center justify-between">
                  <div className="flex min-w-0 items-center gap-2">
                    <span className="truncate font-semibold">{s.display}</span>
                    <span className="text-muted-foreground inline-flex items-center gap-1.5 text-xs">
                      <span
                        className={`inline-block size-2 rounded-full ${
                          online
                            ? 'bg-emerald-500'
                            : state === 'starting'
                              ? 'bg-amber-500'
                              : 'bg-red-500'
                        }`}
                      />
                      {online
                        ? '运行中'
                        : state === 'starting'
                          ? '启动中…'
                          : state === 'stopped'
                            ? '已停止'
                            : '离线'}
                    </span>
                  </div>
                </div>
                <div className="text-muted-foreground text-xs">
                  <div className="truncate">{s.health?.webui_title || ''}</div>
                  <div>
                    端口 :{s.port} · {s.workspace ? `空间 ${s.workspace}` : '默认空间'}
                    {s.health?.core_version ? ` · v${s.health.core_version}` : ''}
                  </div>
                </div>
                <div className="grid grid-cols-4 gap-2">
                  {[
                    { n: stats?.all ?? '-', l: '文档' },
                    { n: stats?.processed ?? '-', l: '已索引' },
                    { n: stats?.failed ?? '-', l: '失败' },
                    { n: s.graph_nodes ?? '-', l: '图节点' }
                  ].map((st) => (
                    <div key={st.l} className="rounded-lg bg-muted/60 px-1 py-2 text-center">
                      <div className="text-base font-bold">{st.n}</div>
                      <div className="text-muted-foreground text-[11px]">{st.l}</div>
                    </div>
                  ))}
                </div>
                <div className="mt-auto flex flex-wrap gap-2">
                  {online ? (
                    <a
                      className="btn primary small"
                      href={`${s.url}/webui/`}
                      target="_blank"
                      rel="noopener noreferrer"
                    >
                      进入 →
                    </a>
                  ) : (
                    <span className="btn small" style={{ opacity: 0.5, pointerEvents: 'none' }}>
                      进入（需启动）
                    </span>
                  )}
                  {canManage && !s.protected && (
                    <>
                      {online ? (
                        <button
                          className="btn small"
                          disabled={busy === s.name}
                          onClick={() => void handleStop(s.name)}
                        >
                          停止
                        </button>
                      ) : (
                        <button
                          className="btn small"
                          disabled={busy === s.name}
                          onClick={() => void handleStart(s.name)}
                        >
                          启动
                        </button>
                      )}
                      <button
                        className="btn danger small"
                        disabled={busy === s.name}
                        onClick={() => void handleDelete(s)}
                      >
                        删除
                      </button>
                    </>
                  )}
                  {canManage && s.protected && <span className="badge">系统空间</span>}
                </div>
              </div>
            )
          })}
        </div>
      )}

      {/* 新建知识库 */}
      <Dialog open={createOpen} onOpenChange={setCreateOpen}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>{t('gatewaySpaces.createTitle', '新建知识库')}</DialogTitle>
            <DialogDescription>
              {t(
                'gatewaySpaces.createDescription',
                '空间名仅限字母/数字/下划线，创建后自动启动。'
              )}
            </DialogDescription>
          </DialogHeader>
          <div className="flex flex-col gap-3">
            <input
              className="w-full rounded-lg border px-3 py-2 text-sm"
              placeholder="空间名（如 project_b）"
              value={newName}
              onChange={(e) => setNewName(e.target.value)}
            />
            <input
              className="w-full rounded-lg border px-3 py-2 text-sm"
              placeholder="显示名（可选，如 项目B）"
              value={newDisplay}
              onChange={(e) => setNewDisplay(e.target.value)}
            />
          </div>
          <div className="modal-actions flex justify-end gap-2 pt-3">
            <Button variant="ghost" size="sm" onClick={() => setCreateOpen(false)}>
              取消
            </Button>
            <Button size="sm" disabled={!newName.trim() || busy === newName} onClick={() => void handleCreate()}>
              创建并启动
            </Button>
          </div>
        </DialogContent>
      </Dialog>
    </div>
  )
}
