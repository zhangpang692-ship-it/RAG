/**
 * Cross-space retrieval panel (admin /webui entry).
 *
 * Streams NDJSON from the Manager gateway (`/api/gateway/query/stream`) —
 * the same protocol the per-space /query/stream speaks (line 1 references,
 * then response chunks, final response_time) — and renders through the
 * same MessageList/ChatMessage chain the retrieval tab uses, so citation
 * markers open the original-document dialog (doc_id + workspace travel on
 * every reference).
 *
 * A session keeps one conversation; the gateway assembles conversation
 * history server-side per submit.
 */

import { useCallback, useEffect, useRef, useState } from 'react'
import { toast } from 'sonner'
import { SendIcon, SquareIcon } from 'lucide-react'

import Button from '@/components/ui/Button'
import Input from '@/components/ui/Input'
import MessageList from '@/features/retrieval/MessageList'
import { managerBaseUrl } from '@/api/manager'
import { errorMessage } from '@/lib/utils'
import { useTranslation as useI18n } from 'react-i18next'
import type { MessageWithError } from '@/types/retrieval'
import type { ReferenceItem } from '@/api/lightrag'

type Phase = 'idle' | 'streaming'

let seq = 0
const nextId = () => `gw-${Date.now()}-${seq++}`

const CrossSpaceRetrievalPanel = () => {
  const { t } = useI18n()
  const [input, setInput] = useState('')
  const [messages, setMessages] = useState<MessageWithError[]>([])
  const [phase, setPhase] = useState<Phase>('idle')
  const [granted, setGranted] = useState<string[]>([])
  const abortRef = useRef<AbortController | null>(null)

  // The portal page stores the user's API key (kc-gateway-api-key); the
  // cross-space query realm is the USER key, never the manager admin key.
  const getPortalApiKey = (): string => localStorage.getItem('kc-gateway-api-key') ?? ''

  useEffect(() => {
    // Whoami: surface the granted workspaces for the placeholder note.
    const apiKey = getPortalApiKey()
    if (!apiKey) return
    fetch(`${managerBaseUrl}/api/gateway/whoami`, {
      headers: { 'X-API-Key': apiKey }
    })
      .then((r) => (r.ok ? r.json() : null))
      .then((d) => {
        if (d?.workspaces) setGranted(d.workspaces)
      })
      .catch(() => {})
  }, [])

  const handleStop = useCallback(() => {
    abortRef.current?.abort()
    abortRef.current = null
    setPhase('idle')
  }, [])

  const submit = useCallback(() => {
    const query = input.trim()
    if (!query || phase === 'streaming') return
    const apiKey = getPortalApiKey()
    if (!apiKey) {
      toast.error(t('gatewayQuery.noApiKey'))
      return
    }

    const userMessage: MessageWithError = {
      id: nextId(),
      content: query,
      role: 'user'
    }
    const assistant: MessageWithError = {
      id: nextId(),
      content: '',
      role: 'assistant'
    }
    setMessages((prev) => [...prev, userMessage, assistant])
    setInput('')
    setPhase('streaming')

    const controller = new AbortController()
    abortRef.current = controller

    const body = JSON.stringify({
      query,
      mode: 'mix',
      // carry prior turns so the gateway's LLM call keeps context
      conversation_history: messages.slice(-6).map((m) => ({
        role: m.role,
        content: m.content
      }))
    })

    const appendToAssistant = (chunk: string) => {
      setMessages((prev) =>
        prev.map((m) => (m.id === assistant.id ? { ...m, content: m.content + chunk } : m))
      )
    }
    const setReferences = (refs: ReferenceItem[]) => {
      setMessages((prev) =>
        prev.map((m) => (m.id === assistant.id ? { ...m, references: refs } : m))
      )
    }

    fetch(`${managerBaseUrl}/api/gateway/query/stream`, {
      method: 'POST',
      headers: { 'X-API-Key': apiKey, 'Content-Type': 'application/json' },
      body,
      signal: controller.signal
    })
      .then(async (resp) => {
        if (!resp.ok || !resp.body) {
          const detail = await resp.text().catch(() => resp.statusText)
          throw new Error(detail.slice(0, 300))
        }
        const reader = resp.body.getReader()
        const decoder = new TextDecoder()
        let buffer = ''
        let sawLine = false
        while (true) {
          const { done, value } = await reader.read()
          if (done) break
          buffer += decoder.decode(value, { stream: true })
          const lines = buffer.split('\n')
          buffer = lines.pop() || ''
          for (const line of lines) {
            const trimmed = line.trim()
            if (!trimmed) continue
            let parsed: Record<string, unknown>
            try {
              parsed = JSON.parse(trimmed)
            } catch {
              continue
            }
            sawLine = true
            if (Array.isArray(parsed.references)) {
              setReferences(parsed.references as ReferenceItem[])
            } else if (typeof parsed.response === 'string') {
              appendToAssistant(parsed.response)
            } else if (typeof parsed.warning === 'string') {
              toast.warning(parsed.warning)
            } else if (typeof parsed.error === 'string') {
              appendToAssistant(`\n\n${parsed.error}`)
            }
          }
        }
        if (!sawLine) {
          appendToAssistant(t('gatewayQuery.emptyResponse'))
        }
      })
      .catch((e: unknown) => {
        if ((e as Error)?.name === 'AbortError') return
        appendToAssistant(`\n\n${t('gatewayQuery.error', { error: errorMessage(e) })}`)
      })
      .finally(() => {
        abortRef.current = null
        setPhase('idle')
      })
  }, [input, phase, messages, t])

  const isLoading = phase === 'streaming'
  const hint = granted.length
    ? t('gatewayQuery.grantedHint', { spaces: granted.join(', ') })
    : t('gatewayQuery.grantedUnknown')

  return (
    <div className="flex h-full flex-col gap-2 p-2">
      <div className="px-2 pt-1 text-xs text-muted-foreground">{hint}</div>
      <div className="min-h-0 grow">
        <MessageList
          messages={messages}
          isLoading={isLoading}
          isActive
          queryProgress={null}
          emptyState={
            <div className="text-center text-sm text-muted-foreground">
              {t('gatewayQuery.startPrompt')}
            </div>
          }
        />
      </div>
      <div className="flex gap-2 px-1 pb-1">
        <Input
          className="grow"
          value={input}
          disabled={isLoading}
          placeholder={t('gatewayQuery.placeholder')}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => e.key === 'Enter' && !e.shiftKey && submit()}
        />
        {isLoading ? (
          <Button type="button" variant="destructive" size="icon" onClick={handleStop} tooltip={t('gatewayQuery.stop')}>
            <SquareIcon className="size-4" />
          </Button>
        ) : (
          <Button type="button" size="icon" onClick={submit} tooltip={t('gatewayQuery.send')} disabled={!input.trim()}>
            <SendIcon className="size-4" />
          </Button>
        )}
      </div>
    </div>
  )
}

export default CrossSpaceRetrievalPanel
