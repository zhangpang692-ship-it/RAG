import { useCallback, useEffect, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'
import {
  CopyIcon,
  KeyRoundIcon,
  PlusIcon,
  RefreshCwIcon,
  TrashIcon,
  UserIcon
} from 'lucide-react'

import Button from '@/components/ui/Button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle
} from '@/components/ui/Dialog'
import Input from '@/components/ui/Input'
import Checkbox from '@/components/ui/Checkbox'
import { errorMessage } from '@/lib/utils'
import { copyToClipboard } from '@/utils/clipboard'
import {
  gatewayAuthMe,
  gatewayCreateUser,
  gatewayGrantableSpaces,
  gatewayList,
  gatewayMintKey,
  gatewayRevokeKey,
  gatewaySetUserGrants,
  gatewayLogin,
  getStoredAdminKey,
  getStoredSession,
  setStoredAdminKey,
  setStoredSession,
  type CreatedUser,
  type GatewayKeyRow,
  type GatewayTable,
  type GrantableSpace,
  type MintedKey,
  type SessionUser
} from '@/api/manager'

/**
 * Gateway administration panel (Manager user/key/grant CRUD).
 *
 * The Manager is a separate origin with its own admin credential: the panel
 * asks for the MANAGER_ADMIN_KEY on first use (persisted in localStorage;
 * clearable via the settings button), then drives the same REST surface the
 * deployment's curl workflow uses.
 */

type LoadState =
  | { phase: 'idle' }
  | { phase: 'loading' }
  | { phase: 'error'; message: string }
  | { phase: 'ready'; table: GatewayTable; spaces: GrantableSpace[] }

const GatewayAdminPanel = () => {
  const { t } = useTranslation()
  const [state, setState] = useState<LoadState>({ phase: 'idle' })
  const [sessionUser, setSessionUser] = useState<SessionUser | null>(null)
  const [authChecked, setAuthChecked] = useState(false)
  const [loginName, setLoginName] = useState('')
  const [loginPassword, setLoginPassword] = useState('')
  const [loginBusy, setLoginBusy] = useState(false)
  // break-glass fallback (collapsed below the login form)
  const [showBreakGlass, setShowBreakGlass] = useState(false)
  const [breakGlassInput, setBreakGlassInput] = useState('')

  const [newUserName, setNewUserName] = useState('')
  const [newUserPassword, setNewUserPassword] = useState('')
  const [newUserRole, setNewUserRole] = useState<'admin' | 'user'>('user')
  const [createdUser, setCreatedUser] = useState<CreatedUser | null>(null)
  const [mintTarget, setMintTarget] = useState<GatewayTable['users'][number] | null>(null)
  const [mintSpaces, setMintSpaces] = useState<string[]>([])
  const [minted, setMinted] = useState<MintedKey | null>(null)
  const [grantsFor, setGrantsFor] = useState<GatewayKeyRow | null>(null)

  const refresh = useCallback(() => {
    // Every setState lives inside the fetch promise chain — the react-hooks
    // lint rule forbids a synchronous setState reachable from an effect body
    // (the loading transition included, hence it rides the first .then).
    Promise.all([gatewayList(), gatewayGrantableSpaces()])
      .then(([table, spaces]) => {
        setState({ phase: 'ready', table, spaces: spaces.spaces })
      })
      .catch((e: unknown) => {
        setState({ phase: 'error', message: errorMessage(e) })
      })
  }, [])

  useEffect(() => {
    // Session restore: a stored session JWT is verified against /auth/me;
    // 401 clears it and shows the login form. Every setState rides the
    // promise chain (the react-hooks rule forbids effect-reachable sync
    // setState), so even the no-credentials path defers via the chain.
    const stored = getStoredSession()
    const breakGlass = getStoredAdminKey()
    if (!stored && !breakGlass) {
      Promise.resolve().then(() => setAuthChecked(true))
      return
    }
    gatewayAuthMe()
      .then((me) => {
        setSessionUser(me)
        setAuthChecked(true)
        if (me.role === 'admin') refresh()
        else setState({ phase: 'idle' })
      })
      .catch(() => {
        setStoredSession('')
        setAuthChecked(true)
      })
  }, [refresh])

  const handleLogin = () => {
    const name = loginName.trim()
    if (!name || !loginPassword || loginBusy) return
    setLoginBusy(true)
    gatewayLogin(name, loginPassword)
      .then((out) => {
        setStoredSession(out.session)
        setSessionUser(out.user)
        setLoginPassword('')
        if (out.user.role === 'admin') refresh()
      })
      .catch((e: unknown) => {
        toast.error(t('gatewayPanel.loginFailed', { error: errorMessage(e) }))
      })
      .finally(() => setLoginBusy(false))
  }

  const submitBreakGlass = () => {
    if (!breakGlassInput.trim()) return
    setStoredAdminKey(breakGlassInput.trim())
    setBreakGlassInput('')
    gatewayAuthMe()
      .then((me) => {
        setSessionUser(me)
        if (me.role === 'admin') refresh()
      })
      .catch(() => setStoredAdminKey(''))
  }

  const handleLogout = () => {
    setStoredSession('')
    if (getStoredAdminKey()) setStoredAdminKey('')
    setSessionUser(null)
    setState({ phase: 'idle' })
  }

  const handleCreateUser = () => {
    const name = newUserName.trim()
    if (!name || newUserPassword.length < 8) return
    gatewayCreateUser(name, newUserPassword, newUserRole)
      .then((created) => {
        setNewUserName('')
        setNewUserPassword('')
        setCreatedUser(created)
        refresh()
      })
      .catch((e: unknown) => {
        toast.error(t('gatewayPanel.actionFailed', { error: errorMessage(e) }))
      })
  }

  const handleMint = async () => {
    if (!mintTarget) return
    try {
      const minted = await gatewayMintKey(mintTarget.user_id, mintSpaces)
      setMinted(minted)
      setMintTarget(null)
      setMintSpaces([])
      await refresh()
    } catch (e) {
      toast.error(t('gatewayPanel.actionFailed', { error: errorMessage(e) }))
    }
  }

  const handleSaveGrants = async () => {
    if (!grantsFor) return
    try {
      await gatewaySetUserGrants(grantsFor.user_id, grantsFor.workspaces)
      setGrantsFor(null)
      toast.success(t('gatewayPanel.grantsSaved'))
      await refresh()
    } catch (e) {
      toast.error(t('gatewayPanel.actionFailed', { error: errorMessage(e) }))
    }
  }

  const handleRevoke = async (key: GatewayKeyRow) => {
    try {
      await gatewayRevokeKey(key.key_id, key.enabled)
      await refresh()
    } catch (e) {
      toast.error(t('gatewayPanel.actionFailed', { error: errorMessage(e) }))
    }
  }

  const copyMinted = async () => {
    if (!minted) return
    const result = await copyToClipboard(minted.key)
    if (result.success) {
      toast.success(t('gatewayPanel.copySuccess'))
    } else {
      toast.error(t('gatewayPanel.copyFailed'))
    }
  }

  const userName = (id: string): string => {
    if (state.phase !== 'ready') return id
    const user = state.table.users.find((u) => u.user_id === id)
    return user?.display_name ?? id
  }

  if (!authChecked) {
    return (
      <div className="mx-auto mt-16 max-w-md rounded-lg border p-6 text-center text-sm text-muted-foreground">
        {t('gatewayPanel.checkingSession')}
      </div>
    )
  }

  if (!sessionUser) {
    return (
      <div className="mx-auto mt-16 max-w-md rounded-lg border p-6">
        <div className="mb-2 flex items-center gap-2 font-semibold">
          <KeyRoundIcon className="size-4" />
          {t('gatewayPanel.loginTitle')}
        </div>
        <p className="mb-4 text-sm text-muted-foreground">
          {t('gatewayPanel.loginDescription')}
        </p>
        <div className="flex flex-col gap-2">
          <Input
            value={loginName}
            onChange={(e) => setLoginName(e.target.value)}
            placeholder={t('gatewayPanel.loginNamePlaceholder')}
            onKeyDown={(e) => e.key === 'Enter' && handleLogin()}
          />
          <Input
            type="password"
            value={loginPassword}
            onChange={(e) => setLoginPassword(e.target.value)}
            placeholder={t('gatewayPanel.loginPasswordPlaceholder')}
            onKeyDown={(e) => e.key === 'Enter' && handleLogin()}
          />
          <Button type="button" size="sm" onClick={handleLogin} disabled={loginBusy}>
            {t('gatewayPanel.loginSubmit')}
          </Button>
        </div>
        {!showBreakGlass ? (
          <button
            type="button"
            className="mt-4 text-xs text-muted-foreground hover:underline"
            onClick={() => setShowBreakGlass(true)}
          >
            {t('gatewayPanel.breakGlassReveal')}
          </button>
        ) : (
          <div className="mt-4 flex gap-2">
            <Input
              type="password"
              value={breakGlassInput}
              onChange={(e) => setBreakGlassInput(e.target.value)}
              placeholder={t('gatewayPanel.adminKeyPlaceholder')}
            />
            <Button type="button" size="sm" variant="outline" onClick={submitBreakGlass}>
              {t('gatewayPanel.adminKeySubmit')}
            </Button>
          </div>
        )}
      </div>
    )
  }

  return (
    <div className="mx-auto w-full max-w-5xl p-4">
      <div className="mb-4 flex items-center justify-between">
        <h2 className="flex items-center gap-2 text-lg font-semibold">
          <UserIcon className="size-5" />
          {t('gatewayPanel.title')}
        </h2>
        <div className="flex items-center gap-2">
          <span className="text-xs text-muted-foreground">
            {sessionUser.display_name}
            <span className="ml-1 rounded bg-muted px-1 py-0.5 text-[10px] uppercase">
              {sessionUser.role}
            </span>
          </span>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => void refresh()}
            tooltip={t('gatewayPanel.refresh')}
          >
            <RefreshCwIcon className="mr-1 size-4" />
            {t('gatewayPanel.refresh')}
          </Button>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={handleLogout}
            tooltip={t('gatewayPanel.logout')}
          >
            {t('gatewayPanel.logout')}
          </Button>
        </div>
      </div>

      {state.phase === 'error' && (
        <div className="mb-4 rounded-md border border-red-300 bg-red-50 p-3 text-sm text-red-700 dark:bg-red-950 dark:text-red-300">
          {t('gatewayPanel.loadFailed', { error: state.message })}
        </div>
      )}

      {state.phase === 'ready' && (
        <>
          <div className="mb-4 flex flex-wrap items-center gap-2">
            <Input
              className="max-w-[180px]"
              value={newUserName}
              onChange={(e) => setNewUserName(e.target.value)}
              placeholder={t('gatewayPanel.newUserPlaceholder')}
            />
            <Input
              className="max-w-[160px]"
              type="password"
              value={newUserPassword}
              onChange={(e) => setNewUserPassword(e.target.value)}
              placeholder={t('gatewayPanel.newUserPasswordPlaceholder')}
            />
            <select
              className="h-9 rounded-md border bg-background px-2 text-sm"
              value={newUserRole}
              onChange={(e) => setNewUserRole(e.target.value as 'admin' | 'user')}
            >
              <option value="user">{t('gatewayPanel.roleUser')}</option>
              <option value="admin">{t('gatewayPanel.roleAdmin')}</option>
            </select>
            <Button
              type="button"
              size="sm"
              onClick={handleCreateUser}
              disabled={!newUserName.trim() || newUserPassword.length < 8}
            >
              <PlusIcon className="mr-1 size-4" />
              {t('gatewayPanel.addUser')}
            </Button>
            <span className="text-xs text-muted-foreground">
              {t('gatewayPanel.createUserHint')}
            </span>
          </div>

          {/* Users */}
          <div className="mb-6 rounded-md border">
            <div className="border-b px-3 py-2 text-sm font-medium">
              {t('gatewayPanel.usersTitle', { count: state.table.users.length })}
            </div>
            {state.table.users.length === 0 ? (
              <div className="px-3 py-6 text-center text-sm text-muted-foreground">
                {t('gatewayPanel.empty')}
              </div>
            ) : (
              <table className="w-full text-sm">
                <tbody>
                  {state.table.users.map((user) => (
                    <tr key={user.user_id} className="border-t">
                      <td className="px-3 py-2">
                        {user.display_name}
                        {(user as { role?: string }).role === 'admin' && (
                          <span className="ml-2 rounded bg-emerald-100 px-1 py-0.5 text-[10px] uppercase text-emerald-700 dark:bg-emerald-900 dark:text-emerald-300">
                            admin
                          </span>
                        )}
                      </td>
                      <td className="px-3 py-2 font-mono text-xs text-muted-foreground">
                        {user.user_id}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>

          {/* Keys */}
          <div className="rounded-md border">
            <div className="border-b px-3 py-2 text-sm font-medium">
              {t('gatewayPanel.keysTitle', { count: state.table.keys.length })}
            </div>
            {state.table.keys.length === 0 ? (
              <div className="px-3 py-6 text-center text-sm text-muted-foreground">
                {t('gatewayPanel.empty')}
              </div>
            ) : (
              <table className="w-full text-sm">
                <thead>
                  <tr className="border-b text-left text-xs text-muted-foreground">
                    <th className="px-3 py-2">{t('gatewayPanel.keyPrefix')}</th>
                    <th className="px-3 py-2">{t('gatewayPanel.keyOwner')}</th>
                    <th className="px-3 py-2">{t('gatewayPanel.keyGrants')}</th>
                    <th className="px-3 py-2">{t('gatewayPanel.keyStatus')}</th>
                    <th className="px-3 py-2"></th>
                  </tr>
                </thead>
                <tbody>
                  {state.table.keys.map((key) => (
                    <tr key={key.key_id} className="border-t">
                      <td className="px-3 py-2 font-mono text-xs">{key.key_prefix}…</td>
                      <td className="px-3 py-2">{userName(key.user_id)}</td>
                      <td className="px-3 py-2 text-xs">{key.workspaces.join(', ') || '—'}</td>
                      <td className="px-3 py-2">
                        <span
                          className={
                            key.enabled
                              ? 'text-xs text-green-600'
                              : 'text-xs text-red-600'
                          }
                        >
                          {t(key.enabled ? 'gatewayPanel.enabled' : 'gatewayPanel.disabled')}
                        </span>
                      </td>
                      <td className="px-3 py-2 text-right">
                        <div className="flex justify-end gap-1">
                          <Button
                            type="button"
                            variant="ghost"
                            size="sm"
                            onClick={() => setGrantsFor({ ...key })}
                          >
                            {t('gatewayPanel.editGrants')}
                          </Button>
                          <Button
                            type="button"
                            variant="ghost"
                            size="icon"
                            side="left"
                            tooltip={t('gatewayPanel.revoke')}
                            onClick={() => void handleRevoke(key)}
                          >
                            <TrashIcon className="size-4 text-red-500" />
                          </Button>
                        </div>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </>
      )}

      {/* Created-account dialog: the ONE-TIME user token the admin hands over */}
      <Dialog open={createdUser !== null} onOpenChange={(o) => !o && setCreatedUser(null)}>
        <DialogContent className="max-w-lg">
          <DialogHeader>
            <DialogTitle>{t('gatewayPanel.createdTitle')}</DialogTitle>
            <DialogDescription>{t('gatewayPanel.createdWarning')}</DialogDescription>
          </DialogHeader>
          <div className="relative rounded-md border bg-muted/30 p-3">
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="absolute top-2 right-2 z-10 size-7"
              onClick={() => {
                if (createdUser) void copyToClipboard(createdUser.user_token)
              }}
              tooltip={t('gatewayPanel.copyTooltip')}
            >
              <CopyIcon className="size-4" />
            </Button>
            <code className="block break-all pr-10 font-mono text-sm">
              {createdUser?.user_token}
            </code>
          </div>
          <p className="text-xs text-muted-foreground">
            {t('gatewayPanel.createdNote', { name: createdUser?.display_name ?? '' })}
          </p>
        </DialogContent>
      </Dialog>

      {/* Mint-key dialog (admin fallback): checkbox list of grantable spaces */}
      <Dialog open={mintTarget !== null} onOpenChange={(o) => !o && setMintTarget(null)}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>{t('gatewayPanel.mintKeyTitle')}</DialogTitle>
            <DialogDescription>
              {t('gatewayPanel.mintKeyDescription', {
                name: mintTarget?.display_name ?? ''
              })}
            </DialogDescription>
          </DialogHeader>
          <div className="flex flex-col gap-2">
            {(state.phase === 'ready' ? state.spaces : []).map((space) => (
              <label key={space.name} className="flex items-center gap-2 text-sm">
                <Checkbox
                  checked={mintSpaces.includes(space.name)}
                  onCheckedChange={(checked) =>
                    setMintSpaces((prev) =>
                      checked
                        ? [...prev, space.name]
                        : prev.filter((n) => n !== space.name)
                    )
                  }
                />
                {space.display} <span className="text-xs text-muted-foreground">({space.name})</span>
              </label>
            ))}
          </div>
          <div className="flex justify-end">
            <Button type="button" size="sm" onClick={() => void handleMint()}>
              {t('gatewayPanel.mintConfirm')}
            </Button>
          </div>
        </DialogContent>
      </Dialog>

      {/* One-time plaintext display */}
      <Dialog open={minted !== null} onOpenChange={(o) => !o && setMinted(null)}>
        <DialogContent className="max-w-lg">
          <DialogHeader>
            <DialogTitle>{t('gatewayPanel.mintedTitle')}</DialogTitle>
            <DialogDescription>{t('gatewayPanel.mintedWarning')}</DialogDescription>
          </DialogHeader>
          <div className="relative rounded-md border bg-muted/30 p-3">
            <Button
              type="button"
              variant="ghost"
              size="icon"
              className="absolute top-2 right-2 z-10 size-7"
              onClick={() => void copyMinted()}
              tooltip={t('gatewayPanel.copyTooltip')}
            >
              <CopyIcon className="size-4" />
            </Button>
            <code className="block break-all pr-10 font-mono text-sm">{minted?.key}</code>
          </div>
        </DialogContent>
      </Dialog>

      {/* Grants editor */}
      <Dialog open={grantsFor !== null} onOpenChange={(o) => !o && setGrantsFor(null)}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>{t('gatewayPanel.grantsTitle')}</DialogTitle>
            <DialogDescription>
              {t('gatewayPanel.grantsDescription', {
                prefix: grantsFor?.key_prefix ?? ''
              })}
            </DialogDescription>
          </DialogHeader>
          <div className="flex flex-col gap-2">
            {(state.phase === 'ready' ? state.spaces : []).map((space) => (
              <label key={space.name} className="flex items-center gap-2 text-sm">
                <Checkbox
                  checked={grantsFor?.workspaces.includes(space.name) ?? false}
                  onCheckedChange={(checked) =>
                    setGrantsFor((prev) =>
                      prev
                        ? {
                          ...prev,
                          workspaces: checked
                            ? [...prev.workspaces, space.name]
                            : prev.workspaces.filter((n) => n !== space.name)
                        }
                        : prev
                    )
                  }
                />
                {space.display} <span className="text-xs text-muted-foreground">({space.name})</span>
              </label>
            ))}
          </div>
          <div className="flex justify-end">
            <Button type="button" size="sm" onClick={() => void handleSaveGrants()}>
              {t('gatewayPanel.grantsSave')}
            </Button>
          </div>
        </DialogContent>
      </Dialog>
    </div>
  )
}

export default GatewayAdminPanel
