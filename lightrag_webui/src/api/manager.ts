/**
 * Space Manager gateway API client (admin surface).
 *
 * Talks to the Space Manager sidecar (127.0.0.1:9630 by default; override
 * with VITE_MANAGER_BASE_URL at build time), NOT to the LightRAG backend —
 * a separate origin with its own credential realm: every call carries the
 * MANAGER_ADMIN_KEY (entered once in the UI, stored in localStorage).
 *
 * The manager itself is loopback-only and single-tenant; this client never
 * goes through the backend axios instance (different auth, different host).
 */

import { errorMessage } from '@/lib/utils'

export const managerBaseUrl: string =
  (import.meta.env.VITE_MANAGER_BASE_URL as string | undefined) ||
  'http://127.0.0.1:9630'

const SESSION_STORAGE = 'kc-session'
const ADMIN_KEY_STORAGE = 'lightrag-manager-admin-key'

/** Session JWT from /api/gateway/auth/login — the primary credential. */
export const getStoredSession = (): string =>
  localStorage.getItem(SESSION_STORAGE) ?? ''

export const setStoredSession = (token: string): void => {
  if (token) {
    localStorage.setItem(SESSION_STORAGE, token)
  } else {
    localStorage.removeItem(SESSION_STORAGE)
  }
}

/** Break-glass static key (kept as an emergency fallback login). */
export const getStoredAdminKey = (): string =>
  localStorage.getItem(ADMIN_KEY_STORAGE) ?? ''

export const setStoredAdminKey = (key: string): void => {
  if (key) {
    localStorage.setItem(ADMIN_KEY_STORAGE, key)
  } else {
    localStorage.removeItem(ADMIN_KEY_STORAGE)
  }
}

export type SessionUser = {
  user_id: string
  display_name: string
  role: 'admin' | 'user'
}

export class ManagerApiError extends Error {
  status: number
  constructor(status: number, message: string) {
    super(message)
    this.status = status
  }
}

async function managerFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const session = getStoredSession()
  const adminKey = getStoredAdminKey()
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
    ...(init?.headers as Record<string, string> | undefined),
  }
  if (session) {
    headers['Authorization'] = `Bearer ${session}`
  } else if (adminKey) {
    headers['X-API-Key'] = adminKey
  }
  let resp: Response
  try {
    resp = await fetch(`${managerBaseUrl}${path}`, { ...init, headers })
  } catch (e) {
    throw new ManagerApiError(0, `Manager unreachable at ${managerBaseUrl}: ${errorMessage(e)}`)
  }
  if (resp.status === 401 || resp.status === 503) {
    let detail = resp.statusText
    try {
      const body = await resp.json()
      detail = body.detail ?? detail
    } catch {
      /* non-JSON */
    }
    throw new ManagerApiError(resp.status, detail)
  }
  if (!resp.ok) {
    let detail = resp.statusText
    try {
      const body = await resp.json()
      detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail ?? body)
    } catch {
      /* non-JSON */
    }
    throw new ManagerApiError(resp.status, detail)
  }
  return (await resp.json()) as T
}

// ---------------------------------------------------------------------------
// Types mirroring the Manager's payloads
// ---------------------------------------------------------------------------

export type GatewayUser = {
  user_id: string
  display_name: string
  role?: 'admin' | 'user'
  /** Account-level grant: knowledge graphs this account may query. Its
   * active (and future, after a key reset) API key inherits this list. */
  workspaces?: string[]
  created_at: string
}

export type GatewayKeyRow = {
  key_id: string
  user_id: string
  key_prefix: string
  workspaces: string[]
  created_at: string
  last_used_at: string | null
  enabled: boolean
}

export type GatewayTable = { users: GatewayUser[]; keys: GatewayKeyRow[] }

export type MintedKey = GatewayKeyRow & { key: string }

/** create_user response: the user row plus the ONE-TIME self-service token. */
export type CreatedUser = GatewayUser & { user_token: string }

export type GrantableSpace = { name: string; display: string; workspace: string }

// ---------------------------------------------------------------------------
// Endpoints
// ---------------------------------------------------------------------------

export const gatewayLogin = (displayName: string, password: string) =>
  managerFetch<{ session: string; user: SessionUser }>('/api/gateway/auth/login', {
    method: 'POST',
    body: JSON.stringify({ display_name: displayName, password }),
  })

export const gatewayAuthMe = () =>
  managerFetch<SessionUser>('/api/gateway/auth/me')

export const isGatewaySessionValid = (): boolean =>
  !!getStoredSession()

// Session warm-up: /main's first paint serializes three probes today
// (backend /auth-status → gateway /auth/me → /api/spaces). The first two are
// independent — GatewayApp reads this cached promise instead of re-fetching,
// so the gateway session check rides IN PARALLEL with the boundary's
// capability probe. Cleared on login/logout (session identity changed).
let sessionUserPromise: Promise<SessionUser> | null = null

/** Start the /auth/me fetch now if a session exists; returns the shared
 * promise (or null when no session is stored — caller redirects). */
export const warmGatewaySessionUser = (): Promise<SessionUser> | null => {
  if (!isGatewaySessionValid()) return null
  sessionUserPromise ??= gatewayAuthMe()
  return sessionUserPromise
}

export const resetGatewaySessionCache = (): void => {
  sessionUserPromise = null
}

export const getGatewaySessionUser = (): Promise<SessionUser> => {
  // Reuse the warm-up result when one is in flight; a bare call (no warm-up)
  // fetches directly. A rejected warm-up clears itself so a retried mount
  // doesn't cache the failure.
  if (sessionUserPromise) return sessionUserPromise
  sessionUserPromise = gatewayAuthMe()
  return sessionUserPromise
}

export const gatewayList = () => managerFetch<GatewayTable>('/api/gateway/users')

export const gatewayCreateUser = (
  displayName: string,
  password: string,
  role: 'admin' | 'user' = 'user'
) =>
  managerFetch<CreatedUser>('/api/gateway/users', {
    method: 'POST',
    body: JSON.stringify({ display_name: displayName, password, role }),
  })

export const gatewayMintKey = (userId: string, workspaces: string[]) =>
  managerFetch<MintedKey>(`/api/gateway/users/${userId}/keys`, {
    method: 'POST',
    body: JSON.stringify({ workspaces }),
  })

export const gatewayRevokeKey = (keyId: string, delete_ = false) =>
  managerFetch<{ key_id: string }>(
    `/api/gateway/keys/${keyId}${delete_ ? '?delete=true' : ''}`,
    { method: 'DELETE' },
  )

/** 账号级赋权：PUT /api/gateway/users/{uid}/grants（该账号的密钥继承）。 */
export const gatewaySetUserGrants = (userId: string, workspaces: string[]) =>
  managerFetch<{ user_id: string; workspaces: string[] }>(
    `/api/gateway/users/${userId}/grants`,
    { method: 'PUT', body: JSON.stringify({ workspaces }) },
  )

export const gatewayGrantableSpaces = () =>
  managerFetch<{ spaces: GrantableSpace[] }>('/api/gateway/spaces')

// ---------------------------------------------------------------------------
// MCP service tab (GatewayMcpView)
// ---------------------------------------------------------------------------

export type McpStatus = {
  enabled: boolean
  endpoint: string
  tools: string[]
  detail: string | null
}

export const managerMcpStatus = () =>
  managerFetch<McpStatus>('/api/manager/mcp_status')

/** whoami for the stored API key: prefix + grants, or has_key=false. */
export type GatewayWhoAmI = {
  user_id: string
  display_name: string | null
  workspaces: string[]
}

export const gatewayWhoAmI = (apiKey: string) =>
  managerFetch<GatewayWhoAmI>('/api/gateway/whoami', {
    method: 'GET',
    headers: { 'X-API-Key': apiKey },
  })

/**
 * The LOGGED-IN account's authorized workspaces (session realm). This is the
 * portal's data-source source of truth: identity is the session JWT, never
 * the localStorage API key (which is the MCP/programmatic credential and may
 * belong to another account after a careless rebind).
 */
export type GatewayMyGrants = {
  user_id: string
  display_name: string
  role: 'admin' | 'user'
  workspaces: string[]
  workspaces_detail: Array<{ workspace: string; name: string; display: string }>
}

export const gatewayMyGrants = () =>
  managerFetch<GatewayMyGrants>('/api/gateway/my/grants')
