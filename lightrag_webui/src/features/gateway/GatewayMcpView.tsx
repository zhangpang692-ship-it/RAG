import { useCallback, useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { PlugZapIcon, CopyIcon, KeyRoundIcon, RefreshCwIcon } from 'lucide-react'

import Button from '@/components/ui/Button'
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle
} from '@/components/ui/Card'
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from '@/components/ui/Tooltip'
import { managerMcpStatus, type McpStatus } from '@/api/manager'
import GatewayKeyDialog from './GatewayKeyDialog'
import { errorMessage } from '@/lib/utils'

const API_KEY_STORAGE = 'kc-gateway-api-key'

type ClientKind = 'claude' | 'cursor' | 'generic'

/** Static tool capability metadata — mirrors the docstrings of the tools
 * registered in deploy/mcp_service/tools/ (the source of truth). Shown as
 * cards between the status overview and the connection info; hovering a
 * card reveals the invocation form. `signature` stays English so the
 * example is copy-pasteable into any MCP client. */
type ToolMeta = {
  name: string
  signature: string
  descKey: string
  fallback: string
}

const TOOL_META: ToolMeta[] = [
  {
    name: 'knowledge_list_authorized_graphs',
    signature: 'knowledge_list_authorized_graphs() → { graphs: [{workspace, display, documents, online}] }',
    descKey: 'gatewayMcp.toolGraphsDesc',
    fallback: '列出你的 API Key 有权限查询的所有知识图谱及文档数/在线状态——一切探索的起点，调用它之后才知道能用 knowledge_search 指定哪个 workspace。'
  },
  {
    name: 'knowledge_search',
    signature: 'knowledge_search(query, workspace?, top_k=10) → { answer, references[{file_path, workspace, doc_id}] }',
    descKey: 'gatewayMcp.toolSearchDesc',
    fallback: '跨空间检索：对全部（或指定 workspace 的）授权知识图谱做混合检索，返回 LLM 综合答案与引用来源。引用的 doc_id 可直接喂给 knowledge_get_document 深读原文。'
  },
  {
    name: 'knowledge_list_documents',
    signature: 'knowledge_list_documents(workspace, status_filter?, limit=50) → { total_count, documents[{doc_id, file_path, status, summary}] }',
    descKey: 'gatewayMcp.toolDocsDesc',
    fallback: '列出一个知识库里的文档清单（标题/状态/时间/doc_id），回答"这个库有什么资料"。配合 status_filter 可只看已处理/处理中的文档。'
  },
  {
    name: 'knowledge_get_document',
    signature: 'knowledge_get_document(workspace, doc_id) → { status, content, content_available }',
    descKey: 'gatewayMcp.toolDocDesc',
    fallback: '按 doc_id 读取一个文档的完整解析文本（超长自动截断），用于核对引用原文或深读单一来源。pending/failed 文档返回 content_available=false 而非报错。'
  },
  {
    name: 'knowledge_list_entities',
    signature: 'knowledge_list_entities(workspace, search?, limit=20) → { entities[{entity_id, entity_type, description, degree}] }',
    descKey: 'gatewayMcp.toolEntitiesDesc',
    fallback: '探索知识图谱的实体：不传 search 返回连接度最高的实体；传 search 则按名称模糊匹配。拿到实体名之后用 knowledge_get_entity_relations 深挖。'
  },
  {
    name: 'knowledge_get_entity_relations',
    signature: 'knowledge_get_entity_relations(workspace, entity_name) → { entity{...}, relations[{source, target, weight, description}] }',
    descKey: 'gatewayMcp.toolRelationsDesc',
    fallback: '列出某个实体的全部直接关系（邻居节点、权重、关系描述），围绕单一实体做图谱深挖——agent 场景高频操作。'
  }
]

/**
 * MCP 服务 tab (GatewayApp) — information surface, visible to every role.
 *
 * Three blocks per design §4 (the §4.4 test-call card is phase 2):
 * - status overview: /mcp enabled + endpoint + current key identity;
 * - connection info: per-client config snippets with copy buttons. The key
 *   is NEVER embedded — the snippet carries a placeholder the user swaps in
 *   (clipboard/chat history do not need a live credential);
 * - tool list: rendered from the Manager's mcp_status (the same names the
 *   /mcp endpoint serves), falling back to "unknown" when the mount is off.
 */
export default function GatewayMcpView() {
  const { t } = useTranslation()
  const [status, setStatus] = useState<McpStatus | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [keyDialogOpen, setKeyDialogOpen] = useState(false)
  const [keyPrefix, setKeyPrefix] = useState<string | null>(null)
  const [copied, setCopied] = useState<string | null>(null)

  const load = useCallback(async () => {
    setLoading(true)
    setError(null)
    try {
      const s = await managerMcpStatus()
      setStatus(s)
    } catch (e) {
      setError(errorMessage(e))
    }
    setLoading(false)
  }, [])

  useEffect(() => {
    void Promise.resolve().then(load)
  }, [load])

  // Key identity: prefix only (the plaintext never leaves localStorage here).
  // Re-read whenever the key dialog closes — that is when a key may have
  // been minted. Async so the react-hooks rule sees no cascading render.
  useEffect(() => {
    void Promise.resolve().then(() => {
      const key = localStorage.getItem(API_KEY_STORAGE) || ''
      setKeyPrefix(key ? `${key.slice(0, 9)}…` : null)
    })
  }, [keyDialogOpen])

  const copyText = useCallback(async (id: string, text: string) => {
    try {
      await navigator.clipboard.writeText(text)
      setCopied(id)
      setTimeout(() => setCopied(null), 1500)
    } catch {
      /* clipboard unavailable — silently ignore, user can select manually */
    }
  }, [])

  const endpoint = status?.endpoint ?? ''

  const configSnippet = (kind: ClientKind): string => {
    if (!endpoint) return ''
    if (kind === 'claude') {
      return JSON.stringify(
        {
          mcpServers: {
            'knowledge-center': {
              url: endpoint,
              headers: { Authorization: 'Bearer <API_KEY>' }
            }
          }
        },
        null,
        2
      )
    }
    if (kind === 'cursor') {
      return JSON.stringify(
        {
          mcpServers: {
            'knowledge-center': {
              url: endpoint,
              headers: { Authorization: 'Bearer <API_KEY>' }
            }
          }
        },
        null,
        2
      )
    }
    return `URL: ${endpoint}\nHeaders:\n  Authorization: Bearer <API_KEY>`
  }

  if (loading && !status) {
    return (
      <div className="flex h-full items-center justify-center text-sm text-muted-foreground">
        {t('gatewayMcp.loading', '加载中…')}
      </div>
    )
  }

  const enabled = status?.enabled ?? false

  return (
    <div className="mx-auto flex max-w-4xl flex-col gap-4 p-4">
      {error && (
        <div className="rounded-lg border border-red-300 bg-red-50 p-3 text-xs text-red-700 dark:border-red-700 dark:bg-red-950 dark:text-red-300">
          {t('gatewayMcp.loadFailed', '无法获取 MCP 服务状态')}: {error}
        </div>
      )}

      {/* 4.1 状态概览 */}
      <Card>
        <CardHeader className="pb-2">
          <CardTitle className="flex items-center gap-2 text-base">
            <PlugZapIcon className="size-4 text-emerald-500" aria-hidden="true" />
            {t('gatewayMcp.statusTitle', 'MCP 服务')}
            <span
              className={`rounded px-1.5 py-0.5 text-[10px] uppercase ${
                enabled
                  ? 'bg-emerald-100 text-emerald-700 dark:bg-emerald-950 dark:text-emerald-300'
                  : 'bg-zinc-200 text-zinc-600 dark:bg-zinc-800 dark:text-zinc-400'
              }`}
            >
              {enabled
                ? t('gatewayMcp.statusRunning', '运行中')
                : t('gatewayMcp.statusDisabled', '未启用')}
            </span>
          </CardTitle>
          <CardDescription>
            {enabled
              ? t('gatewayMcp.statusDescription', '把知识中心的能力以 MCP 工具暴露给外部 AI 客户端（Claude Desktop、Cursor 等）。')
              : (status?.detail ??
                t('gatewayMcp.statusDisabledHint', 'fastmcp 未安装或 Manager 未重启 — MCP 端点当前不可用。'))}
          </CardDescription>
        </CardHeader>
        <CardContent className="flex flex-col gap-2 text-sm">
          <div className="flex items-center gap-2">
            <span className="w-24 shrink-0 text-xs text-muted-foreground">
              {t('gatewayMcp.endpointLabel', '端点')}
            </span>
            <code className="rounded bg-muted px-2 py-1 font-mono text-xs">{endpoint || '—'}</code>
            {endpoint && (
              <Button
                variant="ghost"
                size="icon"
                className="size-6"
                onClick={() => void copyText('endpoint', endpoint)}
              >
                <CopyIcon className="size-3.5" aria-hidden="true" />
              </Button>
            )}
            {copied === 'endpoint' && (
              <span className="text-[10px] text-emerald-600">{t('gatewayMcp.copied', '已复制')}</span>
            )}
          </div>
          <div className="flex items-center gap-2">
            <span className="w-24 shrink-0 text-xs text-muted-foreground">
              {t('gatewayMcp.identityLabel', '当前身份')}
            </span>
            {keyPrefix ? (
              <code className="rounded bg-muted px-2 py-1 font-mono text-xs">{keyPrefix}</code>
            ) : (
              <span className="text-xs text-muted-foreground">
                {t('gatewayMcp.noKey', '未设置密钥')}
              </span>
            )}
            <Button variant="outline" size="sm" className="ml-2 h-7" onClick={() => setKeyDialogOpen(true)}>
              <KeyRoundIcon className="mr-1 size-3.5" aria-hidden="true" />
              {t('gatewayMcp.myKey', '我的密钥')}
            </Button>
          </div>
        </CardContent>
      </Card>

      {/* 工具能力卡片：位于状态概览之后、连接信息之前 */}
      <div className="flex flex-col gap-2">
        <div className="flex items-center justify-between px-1">
          <h3 className="text-sm font-medium">{t('gatewayMcp.toolsTitle', '工具清单')}</h3>
          <Button variant="ghost" size="icon" className="size-6" onClick={() => void load()}>
            <RefreshCwIcon className="size-3.5" aria-hidden="true" />
          </Button>
        </div>
        {enabled ? (
          <TooltipProvider delayDuration={150}>
            <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
              {TOOL_META.map((tool) => {
                const live = status?.tools.includes(tool.name)
                return (
                  <Tooltip key={tool.name}>
                    <TooltipTrigger asChild>
                      <div
                        className={`rounded-lg border p-3 text-left transition-colors ${
                          live
                            ? 'hover:border-emerald-400/60 hover:bg-emerald-50/40 dark:hover:bg-emerald-950/30'
                            : 'opacity-60'
                        }`}
                      >
                        <div className="mb-1.5 flex items-center gap-2">
                          <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-[11px] text-emerald-700 dark:text-emerald-300">
                            {tool.name}
                          </code>
                          {!live && (
                            <span className="rounded bg-zinc-200 px-1 py-0.5 text-[10px] text-zinc-500 dark:bg-zinc-800 dark:text-zinc-400">
                              {t('gatewayMcp.toolNotRegistered', '未注册')}
                            </span>
                          )}
                        </div>
                        <p className="text-xs leading-relaxed text-muted-foreground">
                          {t(tool.descKey, tool.fallback)}
                        </p>
                      </div>
                    </TooltipTrigger>
                    <TooltipContent side="top" className="max-w-[min(28rem,calc(100vw-2rem))]">
                      <p className="font-mono text-[11px] leading-relaxed break-all">{tool.signature}</p>
                    </TooltipContent>
                  </Tooltip>
                )
              })}
            </div>
          </TooltipProvider>
        ) : (
          <p className="px-1 text-xs text-muted-foreground">
            {t('gatewayMcp.toolsUnavailable', 'MCP 服务未启用 — 启用后此处列出可用工具。')}
          </p>
        )}
      </div>

      {/* 4.2 连接信息 */}
      <Card>
        <CardHeader className="pb-2">
          <CardTitle className="text-base">{t('gatewayMcp.connectionTitle', '连接信息')}</CardTitle>
          <CardDescription>
            {t(
              'gatewayMcp.connectionDescription',
              '协议：Streamable HTTP + Bearer 鉴权。把 <API_KEY> 替换为你的密钥（「我的密钥」中生成）。'
            )}
          </CardDescription>
        </CardHeader>
        <CardContent className="flex flex-col gap-3">
          {(['claude', 'cursor', 'generic'] as ClientKind[]).map((kind) => (
            <div key={kind} className="rounded-lg border p-3">
              <div className="mb-2 flex items-center justify-between">
                <span className="text-xs font-medium">
                  {kind === 'claude'
                    ? 'Claude Desktop'
                    : kind === 'cursor'
                      ? 'Cursor'
                      : t('gatewayMcp.genericClient', '通用 MCP 客户端')}
                </span>
                <Button
                  variant="ghost"
                  size="sm"
                  className="h-6 text-xs"
                  onClick={() => void copyText(kind, configSnippet(kind))}
                  disabled={!endpoint}
                >
                  <CopyIcon className="mr-1 size-3" aria-hidden="true" />
                  {copied === kind ? t('gatewayMcp.copied', '已复制') : t('gatewayMcp.copySnippet', '复制配置')}
                </Button>
              </div>
              <pre className="overflow-x-auto rounded bg-muted p-2 font-mono text-[11px] leading-relaxed">
                {configSnippet(kind) || '—'}
              </pre>
            </div>
          ))}
        </CardContent>
      </Card>

      <GatewayKeyDialog open={keyDialogOpen} onOpenChange={setKeyDialogOpen} />
    </div>
  )
}
