import { create } from 'zustand'

/**
 * Whether this server is the deployment's MAIN space (the gateway
 * administration surface's home).
 *
 * Delivered by `/health` (`configuration.workspace`): the main space runs
 * with an empty workspace value, every sub-space has a named one. The two
 * gateway tabs (用户管理 / 跨空间检索) render only here — a sub-space has no
 * gateway to administrate, and its query traffic belongs to the portal's
 * cross-space search or its own retrieval tab.
 *
 * NEVER persisted to localStorage: the same browser may open the main space
 * and a sub-space side by side, and each page load must re-derive the flag
 * from the server it is actually talking to.
 *
 * Older servers omit `configuration.workspace`; `applyMainSpaceFlag` then
 * leaves the current value untouched, and the default (`true`) keeps the
 * tabs exactly as they were before this flag existed.
 */
interface MainSpaceState {
  isMainSpace: boolean
  setMainSpace: (isMainSpace: boolean) => void
}

export const useMainSpaceStore = create<MainSpaceState>()((set) => ({
  isMainSpace: true,
  setMainSpace: (isMainSpace: boolean) => set({ isMainSpace })
}))

/**
 * Adopt the flag from a /health response.
 *
 * Only a real boolean is applied. Everything else — an older server that
 * omits the field, or a failed poll — must leave the last known value alone:
 * a failed poll is not a statement that this became a sub-space.
 */
export const applyMainSpaceFlag = (value: unknown): void => {
  if (typeof value !== 'boolean') return
  useMainSpaceStore.getState().setMainSpace(value)
}
