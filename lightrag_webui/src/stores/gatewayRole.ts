import { create } from 'zustand'

/**
 * The gateway session's role ('admin' | 'user') for the admin WebUI shell.
 *
 * Delivered by the Manager's /api/gateway/auth/me (gateway session realm,
 * kc-session) — a DIFFERENT credential domain from the backend auth store.
 * Read once at GatewayApp mount; null before that / on older sessions.
 *
 * null means "unknown" — the header treats unknown as non-admin and hides
 * the gateway tabs until a role arrives (fail-closed for admin surfaces).
 */
interface GatewayRoleState {
  role: 'admin' | 'user' | null
  setRole: (role: 'admin' | 'user' | null) => void
}

export const useGatewayRoleStore = create<GatewayRoleState>()((set) => ({
  role: null,
  setRole: (role) => set({ role })
}))
