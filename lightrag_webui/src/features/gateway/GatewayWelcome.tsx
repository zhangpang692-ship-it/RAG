import { Navigate } from 'react-router-dom'
import { isGatewaySessionValid } from '@/api/manager'

/**
 * The main-portal entry's public welcome page (unauthenticated default).
 *
 * A valid gateway session (kc-session from login.html) skips straight to the
 * app; otherwise the only action is "Go to sign in" → login.html — the fancy
 * gradient login page of this deployment. Styling mirrors that page's
 * gradient + glass-card look, in Tailwind utilities (the .scene/.card classes
 * live only in the legacy portal.html <style> block).
 */
export default function GatewayWelcome() {
  // Login state for THIS entry is the gateway session only. The backend
  // guest session (auth-disabled deployments auto-login) is a different
  // realm and must NOT satisfy this entry's guard — mixing the two caused a
  // welcome<->app redirect loop (blank page under navigation throttling).
  if (isGatewaySessionValid()) {
    return <Navigate to="/" replace />
  }

  return (
    <div className="relative flex min-h-screen items-center justify-center overflow-hidden bg-gradient-to-br from-slate-900 via-teal-900 to-slate-900">
      {/* aurora blobs */}
      <div className="pointer-events-none absolute -left-24 -top-32 h-96 w-96 rounded-full bg-emerald-500 opacity-40 blur-3xl" />
      <div className="pointer-events-none absolute -bottom-24 -right-20 h-80 w-80 rounded-full bg-sky-500 opacity-40 blur-3xl" />
      <div className="pointer-events-none absolute left-[55%] top-[40%] h-56 w-56 rounded-full bg-violet-500 opacity-30 blur-3xl" />
      <div className="relative z-10 w-full max-w-md rounded-2xl border border-white/15 bg-white/5 p-10 text-center shadow-2xl backdrop-blur-xl">
        <div className="mx-auto mb-6 flex h-14 w-14 items-center justify-center rounded-2xl bg-gradient-to-br from-emerald-500 to-emerald-700 text-2xl text-white shadow-lg shadow-emerald-500/50">
          ⚡
        </div>
        <h1 className="mb-2 text-2xl font-bold tracking-wide text-white">知识中心</h1>
        <p className="mb-8 text-xs tracking-[0.3em] text-white/50">KNOWLEDGE CENTER</p>
        <p className="mb-8 text-sm text-white/70">跨空间检索 · 多知识库统一入口</p>
        <a
          href="/webui/login.html"
          className="block w-full rounded-xl bg-gradient-to-br from-emerald-500 to-emerald-700 px-5 py-3 font-semibold tracking-widest text-white shadow-lg shadow-emerald-500/40 transition-transform hover:-translate-y-0.5 hover:shadow-xl"
        >
          前往登录
        </a>
        <div className="mt-8 text-[11px] tracking-wide text-white/35">
          企业知识库平台 · 智能检索
        </div>
      </div>
    </div>
  )
}
