import { useCallback, useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'

import Button from '@/components/ui/Button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle
} from '@/components/ui/Dialog'
import { managerBaseUrl } from '@/api/manager'

/**
 * 我的密钥 dialog (GatewayApp header).
 *
 * 用户令牌绑定 → 自助生成/重置 API 密钥（明文仅显示一次）。密钥存
 * localStorage kc-gateway-api-key，跨空间检索用它作为 X-API-Key 凭证。
 * 会话凭证：用户令牌（管理员建号时发的一次性令牌，存 kc-gateway-user-token）。
 */
export default function GatewayKeyDialog({ open, onOpenChange }: {
  open: boolean
  onOpenChange: (open: boolean) => void
}) {
  const { t } = useTranslation()
  const [step, setStep] = useState<'token' | 'manage' | 'minted'>('token')
  const [tokenInput, setTokenInput] = useState('')
  const [view, setView] = useState<{
    has_key: boolean
    key_prefix?: string
    workspaces?: string[]
  } | null>(null)
  const [mintedKey, setMintedKey] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [inlineError, setInlineError] = useState<string | null>(null)
  const tokenInputRef = useRef<HTMLInputElement | null>(null)

  const getUserToken = () => localStorage.getItem('kc-gateway-user-token') || ''
  const mFetch = useCallback(async (path: string, body: Record<string, unknown>) => {
    const resp = await fetch(`${managerBaseUrl}${path}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    })
    const data = await resp.json().catch(() => ({}))
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`)
    return data
  }, [])

  const loadView = useCallback(async () => {
    const token = localStorage.getItem('kc-gateway-user-token') || ''
    if (!token) {
      setStep('token')
      return
    }
    setBusy(true)
    try {
      const v = await mFetch('/api/gateway/my/key/view', { user_token: token })
      setView(v)
      setStep('manage')
    } catch {
      localStorage.removeItem('kc-gateway-user-token')
      setStep('token')
    }
    setBusy(false)
  }, [mFetch])

  useEffect(() => {
    if (!open) return
    // Every setState lives inside the promise chain — the react-hooks rule
    // forbids a synchronous setState reachable from an effect body.
    Promise.resolve()
      .then(() => {
        setMintedKey(null)
        setInlineError(null)
        if (!getUserToken()) {
          setStep('token')
          return
        }
        return loadView()
      })
      .catch(() => setStep('token'))
  }, [open, loadView])

  const submitToken = async () => {
    const token = tokenInput.trim()
    if (!token) return
    setBusy(true)
    try {
      const v = await mFetch('/api/gateway/my/key/view', { user_token: token })
      localStorage.setItem('kc-gateway-user-token', token)
      setView(v)
      setStep('manage')
    } catch (e) {
      setInlineError((e as Error).message)
    }
    setBusy(false)
  }

  const resetMyKey = async () => {
    if (!confirm(t('gatewayKey.resetConfirm', '重置后旧密钥立即失效，新密钥继承账号授权。确定继续？'))) return
    setBusy(true)
    try {
      const minted = await mFetch('/api/gateway/my/key', { user_token: getUserToken() })
      localStorage.setItem('kc-gateway-api-key', minted.key)
      setMintedKey(minted.key)
      setStep('minted')
    } catch (e) {
      setInlineError((e as Error).message)
    }
    setBusy(false)
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-md">
        <DialogHeader>
          <DialogTitle>{t('gatewayKey.title', '我的 API 密钥')}</DialogTitle>
          <DialogDescription>
            {t(
              'gatewayKey.description',
              '密钥是跨空间检索的凭证。生成需要你的用户令牌（管理员建号时发放）。'
            )}
          </DialogDescription>
        </DialogHeader>

        {inlineError && (
          <div className="rounded-lg border border-red-300 bg-red-50 p-2.5 text-xs text-red-700 dark:bg-red-950 dark:text-red-300">
            {inlineError}
          </div>
        )}

        {step === 'token' && (
          <div className="flex flex-col gap-3">
            <input
              ref={tokenInputRef}
              type="password"
              className="w-full rounded-lg border px-3 py-2 text-sm"
              placeholder={t('gatewayKey.tokenPlaceholder', '用户令牌（u…）')}
              value={tokenInput}
              onChange={(e) => setTokenInput(e.target.value)}
              onKeyDown={(e) => e.key === 'Enter' && void submitToken()}
            />
            <p className="text-muted-foreground text-xs">
              {t('gatewayKey.tokenHint', '令牌仅用于生成/重置密钥；生成的 API 密钥才是日常检索用的凭证。')}
            </p>
            <Button size="sm" disabled={busy || !tokenInput.trim()} onClick={() => void submitToken()}>
              {busy ? '…' : t('gatewayKey.bindToken', '绑定令牌')}
            </Button>
          </div>
        )}

        {step === 'manage' && view && (
          <div className="flex flex-col gap-3">
            <div className="rounded-lg border p-3 text-sm">
              {view.has_key ? (
                <>
                  <div className="mb-1">
                    <span className="text-muted-foreground mr-2 text-xs">
                      {t('gatewayKey.currentKey', '当前密钥')}
                    </span>
                    <code className="rounded bg-muted px-1.5 py-0.5 font-mono text-xs">
                      {view.key_prefix}…
                    </code>
                  </div>
                  <div className="text-xs">
                    <span className="text-muted-foreground mr-2">
                      {t('gatewayKey.currentGrants', '授权知识库')}
                    </span>
                    {(view.workspaces || []).length
                      ? (view.workspaces || []).map((w) => (w === '' ? '主空间' : w)).join('、')
                      : t('gatewayKey.noGrants', '暂无 — 管理员尚未为你的账号分配知识库')}
                  </div>
                </>
              ) : (
                <span className="text-muted-foreground text-xs">
                  {t('gatewayKey.noKey', '还没有密钥 — 点击下方按钮立即生成。')}
                </span>
              )}
            </div>
            <Button variant="destructive" size="sm" disabled={busy} onClick={() => void resetMyKey()}>
              {t('gatewayKey.reset', '生成新密钥（旧密钥立即失效）')}
            </Button>
          </div>
        )}

        {step === 'minted' && (
          <div className="flex flex-col gap-3">
            <div className="rounded-lg border border-emerald-300 bg-emerald-50 p-3 text-xs text-emerald-800 dark:border-emerald-700 dark:bg-emerald-950 dark:text-emerald-300">
              {t('gatewayKey.mintedNotice', '✅ 密钥已生成。立即复制——明文仅显示这一次。权限继承你的账号（管理员可调整）。')}
            </div>
            <div className="relative rounded-lg border bg-muted p-3 pr-20 font-mono text-xs break-all">
              {mintedKey}
              <button
                className="absolute right-2 top-2 rounded border px-2 py-0.5 text-[11px]"
                onClick={() => mintedKey && navigator.clipboard.writeText(mintedKey)}
              >
                {t('gatewayKey.copy', '复制')}
              </button>
            </div>
            <Button size="sm" onClick={() => onOpenChange(false)}>
              {t('gatewayKey.done', '完成')}
            </Button>
          </div>
        )}
      </DialogContent>
    </Dialog>
  )
}
