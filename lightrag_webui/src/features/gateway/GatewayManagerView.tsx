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
import Input from '@/components/ui/Input'
import { errorMessage } from '@/lib/utils'
import {
  gatewayCreateUser,
  gatewayGrantableSpaces,
  gatewayList,
  gatewaySetUserGrants,
  type GatewayTable,
  type GrantableSpace
} from '@/api/manager'

type LoadState =
  | { phase: 'idle' }
  | { phase: 'loading' }
  | { phase: 'error'; message: string }
  | { phase: 'ready'; table: GatewayTable; spaces: GrantableSpace[] }

/**
 * 用户管理 tab (GatewayApp, admin only).
 *
 * 账号级赋权：权限清单挂在【账号】上（user.workspaces），当前及未来重置的
 * API 密钥都在查询时继承这份清单 — 重置密钥不需要重新勾选。
 */
export default function GatewayManagerView() {
  const { t } = useTranslation()
  const [state, setState] = useState<LoadState>({ phase: 'loading' })
  const [newUserName, setNewUserName] = useState('')
  const [newUserPassword, setNewUserPassword] = useState('')
  const [newUserRole, setNewUserRole] = useState<'admin' | 'user'>('user')
  const [grantsFor, setGrantsFor] = useState<GatewayTable['users'][number] | null>(null)
  const [grantsSelected, setGrantsSelected] = useState<string[]>([])
  const [grantsSearch, setGrantsSearch] = useState('')

  const refresh = useCallback(() => {
    // setState 全部在 promise 链内 — effect 可达的同步 setState 被
    // react-hooks 规则禁止。
    Promise.all([gatewayList(), gatewayGrantableSpaces()])
      .then(([table, spaces]) => {
        setState({ phase: 'ready', table, spaces: spaces.spaces })
      })
      .catch((e: unknown) => {
        setState({ phase: 'error', message: errorMessage(e) })
      })
  }, [])

  useEffect(() => {
    refresh()
  }, [refresh])

  const handleCreateUser = () => {
    const name = newUserName.trim()
    if (!name || newUserPassword.length < 8) return
    gatewayCreateUser(name, newUserPassword, newUserRole)
      .then(() => {
        setNewUserName('')
        setNewUserPassword('')
        toast.success(t('gatewayPanel.userCreated'))
        refresh()
      })
      .catch((e: unknown) => {
        toast.error(t('gatewayPanel.actionFailed', { error: errorMessage(e) }))
      })
  }


  const saveGrants = () => {
    if (!grantsFor) return
    gatewaySetUserGrants(grantsFor.user_id, grantsSelected)
      .then(() => {
        toast.success(t('gatewayPanel.grantsSaved'))
        setGrantsFor(null)
        refresh()
      })
      .catch((e: unknown) => {
        toast.error(t('gatewayPanel.actionFailed', { error: errorMessage(e) }))
      })
  }

  const filteredSpaces = (spaces: GrantableSpace[]) => {
    const q = grantsSearch.trim().toLowerCase()
    if (!q) return spaces
    return spaces.filter((s) => (s.display + ' ' + s.name).toLowerCase().includes(q))
  }

  return (
    <div className="mx-auto w-full max-w-5xl p-4">
      <div className="mb-4 flex items-center justify-between">
        <h2 className="flex items-center gap-2 text-lg font-semibold">
          {t('gatewayPanel.title', '用户与密钥管理')}
        </h2>
        <Button
          type="button"
          variant="outline"
          size="sm"
          onClick={refresh}
          tooltip={t('gatewayPanel.refresh', '刷新')}
        >
          <RefreshCwIcon className="mr-1 size-4" />
          {t('gatewayPanel.refresh', '刷新')}
        </Button>
      </div>

      {state.phase === 'error' && (
        <div className="mb-4 rounded-lg border border-red-300 bg-red-50 p-3 text-sm text-red-700 dark:bg-red-950 dark:text-red-300">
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
              placeholder={t('gatewayPanel.newUserPlaceholder', '显示名（登录名）')}
            />
            <Input
              className="max-w-[160px]"
              type="password"
              value={newUserPassword}
              onChange={(e) => setNewUserPassword(e.target.value)}
              placeholder={t('gatewayPanel.newUserPasswordPlaceholder', '初始密码（≥8位）')}
            />
            <select
              className="h-9 rounded-md border bg-background px-2 text-sm"
              value={newUserRole}
              onChange={(e) => setNewUserRole(e.target.value as 'admin' | 'user')}
            >
              <option value="user">{t('gatewayPanel.roleUser', '普通用户')}</option>
              <option value="admin">{t('gatewayPanel.roleAdmin', '管理员')}</option>
            </select>
            <Button
              type="button"
              size="sm"
              onClick={handleCreateUser}
              disabled={!newUserName.trim() || newUserPassword.length < 8}
            >
              ＋ {t('gatewayPanel.addUser', '创建账号')}
            </Button>
            <span className="text-muted-foreground text-xs">
              {t(
                'gatewayPanel.createUserHint',
                '把显示名和密码告诉用户；用户在「我的密钥」里生成 API 密钥后，点其「知识库权限」勾选可访问的知识库。'
              )}
            </span>
          </div>

          <div className="gw-panel mb-6 overflow-hidden rounded-xl border">
            <div className="gw-panel-head border-b px-4 py-2.5 text-sm font-medium">
              {t('gatewayPanel.usersTitle', { count: state.table.users.length })}
            </div>
            {state.table.users.length === 0 ? (
              <div className="gw-empty px-4 py-6 text-center text-sm">
                {t('gatewayPanel.empty', '还没有账号。')}
              </div>
            ) : (
              <table className="w-full text-sm">
                <thead>
                  <tr className="border-b text-left text-xs text-muted-foreground">
                    <th className="px-4 py-2">显示名</th>
                    <th className="px-4 py-2">角色</th>
                    <th className="px-4 py-2">知识库权限</th>
                    <th className="px-4 py-2">ID</th>
                    <th className="px-4 py-2">创建时间</th>
                  </tr>
                </thead>
                <tbody>
                  {state.table.users.map((u) => {
                    const wsList = (u.workspaces || []).map((w) =>
                      w === '' ? '主空间' : w
                    )
                    return (
                      <tr key={u.user_id} className="border-t">
                        <td className="px-4 py-2.5 font-medium">{u.display_name}</td>
                        <td className="px-4 py-2.5">
                          <span className="gw-role-tag">{u.role}</span>
                        </td>
                        <td className="px-4 py-2.5">
                          {wsList.length ? (
                            <span className="gw-mono text-[11px]">
                              {wsList.join('、')}
                            </span>
                          ) : (
                            <span className="gw-muted text-xs">未授权</span>
                          )}
                        </td>
                        <td className="gw-mono text-muted-foreground px-4 py-2.5 text-xs">
                          {u.user_id}
                        </td>
                        <td className="text-muted-foreground px-4 py-2.5 text-xs">
                          {(u.created_at || '').slice(0, 10)}
                        </td>
                        <td className="px-4 py-2.5 text-right">
                          <Button
                            type="button"
                            size="sm"
                            variant="outline"
                            onClick={() => setGrantsFor(u)}
                          >
                            知识库权限
                          </Button>
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            )}
          </div>

          <div className="gw-panel overflow-hidden rounded-xl border">
            <div className="gw-panel-head border-b px-4 py-2.5 text-sm font-medium">
              {t('gatewayPanel.keysTitle', { count: state.table.keys.length })}
              <span className="text-muted-foreground text-xs font-normal">
                {t(
                  'gatewayPanel.keysNote',
                  '权限跟随账号 — 在上方账号行点「知识库权限」进行分配'
                )}
              </span>
            </div>
            {state.table.keys.length === 0 ? (
              <div className="gw-empty px-4 py-6 text-center text-sm">
                {t('gatewayPanel.noKeysYet', '还没有 API 密钥。用户在「我的密钥」里自助创建后，这里会出现对应行。')}
              </div>
            ) : (
              <table className="w-full text-sm">
                <thead>
                  <tr className="border-b text-left text-xs text-muted-foreground">
                    <th className="px-4 py-2">密钥</th>
                    <th className="px-4 py-2">归属</th>
                    <th className="px-4 py-2">继承权限</th>
                    <th className="px-4 py-2">状态</th>
                    <th className="px-4 py-2">最近使用</th>
                  </tr>
                </thead>
                <tbody>
                  {state.table.keys.map((k) => {
                    const owner = state.table.users.find(
                      (u) => u.user_id === k.user_id
                    )
                    const ws = (owner?.workspaces || []).map((w) =>
                      w === '' ? '主空间' : w
                    )
                    return (
                      <tr key={k.key_id} className="border-t">
                        <td className="gw-mono px-4 py-2.5 text-xs">{k.key_prefix}…</td>
                        <td className="px-4 py-2.5">{owner?.display_name ?? k.user_id}</td>
                        <td className="px-4 py-2.5 text-xs">
                          {ws.length ? ws.join('、') : '未授权'}
                        </td>
                        <td className="px-4 py-2.5">
                          <span
                            className={
                              k.enabled
                                ? 'text-xs text-green-600'
                                : 'text-xs text-red-600'
                            }
                          >
                            {k.enabled ? '启用' : '已吊销'}
                          </span>
                        </td>
                        <td className="text-muted-foreground px-4 py-2.5 text-xs">
                          {k.last_used_at ? k.last_used_at.slice(0, 16).replace('T', ' ') : '—'}
                        </td>
                      </tr>
                    )
                  })}
                </tbody>
              </table>
            )}
          </div>
        </>
      )}

      {/* 知识库权限弹窗 */}
      <Dialog open={grantsFor !== null} onOpenChange={(o) => !o && setGrantsFor(null)}>
        <DialogContent className="max-w-md">
          <DialogHeader>
            <DialogTitle>
              {t('gatewayPanel.grantsTitle', '知识库权限')}
              {grantsFor ? ` — ${grantsFor.display_name}` : ''}
            </DialogTitle>
            <DialogDescription>
              {t(
                'gatewayPanel.grantsDescription',
                '勾选 = 该账号可跨空间检索对应知识库；其当前及未来重置的 API 密钥都继承这份权限。保存立即生效。'
              )}
            </DialogDescription>
          </DialogHeader>
          <input
            className="mb-2 w-full rounded-lg border px-3 py-2 text-sm"
            placeholder={t('gatewayPanel.grantsSearchPlaceholder', '搜索知识库…')}
            value={grantsSearch}
            onChange={(e) => setGrantsSearch(e.target.value)}
          />
          <div className="mb-2 flex gap-2">
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() =>
                setGrantsSelected(
                  filteredSpaces(state.phase === 'ready' ? state.spaces : []).map((s) =>
                    s.workspace || (s.name === 'main' ? '' : s.name)
                  )
                )
              }
            >
              全选
            </Button>
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => setGrantsSelected([])}
            >
              全不选
            </Button>
            <span className="text-muted-foreground self-center text-xs">
              {t('gatewayPanel.grantsSelectedCount', {
                selected: grantsSelected.length,
                total: state.phase === 'ready' ? state.spaces.length : 0
              })}
            </span>
          </div>
          <div className="max-h-[40vh] overflow-y-auto rounded-lg border p-2">
            {state.phase === 'ready' ? (
              filteredSpaces(state.spaces).map((s) => {
                const ws = s.workspace || (s.name === 'main' ? '' : s.name)
                return (
                  <label key={s.name} className="flex cursor-pointer items-center gap-2.5 px-1 py-1.5 text-sm hover:bg-muted/50">
                    <input
                      type="checkbox"
                      className="accent-emerald-600"
                      checked={grantsSelected.includes(ws)}
                      onChange={(e) =>
                        setGrantsSelected((prev) =>
                          e.target.checked
                            ? [...new Set([...prev, ws])]
                            : prev.filter((w) => w !== ws)
                        )
                      }
                    />
                    <span className="font-medium">{s.display}</span>
                    <span className="text-muted-foreground text-xs">({s.name})</span>
                  </label>
                )
              })
            ) : (
              <div className="gw-empty">加载中…</div>
            )}
          </div>
          <div className="flex justify-end pt-2">
            <Button size="sm" onClick={saveGrants}>
              {t('gatewayPanel.grantsSave', '保存权限')}
            </Button>
          </div>
        </DialogContent>
      </Dialog>
    </div>
  )
}
