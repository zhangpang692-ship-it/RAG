import { useCallback, useEffect, useRef, useState } from 'react'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'
import { CopyIcon, DownloadIcon, FileTextIcon, LoaderIcon } from 'lucide-react'

import Button from '@/components/ui/Button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle
} from '@/components/ui/Dialog'
import {
  downloadDocumentSource,
  fetchDocumentSourceBlob,
  getDocumentById,
  type DocumentContentResponse,
  type DocumentSourceBlob
} from '@/api/lightrag'
import { copyToClipboard } from '@/utils/clipboard'
import { errorMessage } from '@/lib/utils'

/**
 * Display cap for very large documents. The server returns full_docs content
 * whole (no truncation there); this trims the DISPLAY only so a multi-MB
 * document cannot freeze the dialog — the notice below the pre names the cap.
 */
const MAX_DISPLAY_CHARS = 200_000

type LoadState =
  | { phase: 'loading' }
  | { phase: 'error'; message: string }
  | { phase: 'loaded'; doc: DocumentContentResponse }

type PreviewState =
  | { kind: 'none' }
  | { kind: 'loading' }
  | { kind: 'failed' }
  | { kind: 'ready'; source: DocumentSourceBlob; url: string; mode: 'pdf' | 'image' }

/** Media types the browser can render in-dialog. */
const PDF_MIME = 'application/pdf'
const IMAGE_MIME_PREFIX = 'image/'

function previewModeFor(mediaType: string): 'pdf' | 'image' | null {
  const type = mediaType.split(';')[0].trim().toLowerCase()
  if (type === PDF_MIME) return 'pdf'
  if (type.startsWith(IMAGE_MIME_PREFIX)) return 'image'
  return null
}

/**
 * Shared "view original document" modal.
 *
 * Used by the Document Manager table (click on ID / file name) and by the
 * retrieval citation markers (click on a `[^n]` footnote ref). Controlled
 * dialog: fetches `GET /documents/{docId}` when opened, so closed instances
 * never issue requests.
 *
 * When the pre-parse source file is archived AND the browser can render it
 * (PDF / image), the source is fetched as a typed Blob and shown natively
 * (iframe / img) as the default tab, with the parsed text one click away —
 * the parsed text is what retrieval actually consumed, so it stays reachable.
 * Unrenderable formats (docx, txt, ...) keep the parsed text as the only view.
 */
const DocumentContentDialog = ({
  open,
  docId,
  docTitle,
  onOpenChange
}: {
  open: boolean
  docId: string | null
  docTitle?: string
  onOpenChange: (open: boolean) => void
}) => {
  const { t } = useTranslation()
  const [state, setState] = useState<LoadState>({ phase: 'loading' })
  // Guards stale responses: only the fetch matching the CURRENT open docId may
  // settle the state (a fast close/reopen must not let the old response win).
  const requestIdRef = useRef(0)
  const [preview, setPreview] = useState<PreviewState>({ kind: 'none' })
  const previewUrlRef = useRef<string | null>(null)
  // Which view is shown when both are available. Defaults to the original
  // file (the thing the user asked to see); the parsed text is one click away.
  const [view, setView] = useState<'original' | 'parsed'>('original')

  const releasePreviewUrl = useCallback(() => {
    if (previewUrlRef.current) {
      URL.revokeObjectURL(previewUrlRef.current)
      previewUrlRef.current = null
    }
  }, [])

  const fetchContent = useCallback(
    (requestedDocId: string) => {
      const requestId = ++requestIdRef.current
      // Async boundary before the first setState: the react-hooks lint rule
      // forbids a synchronous setState from an effect body; the promise chain
      // below is async by construction, and the loading transition just needs
      // to land in the same task batch as the fetch start.
      Promise.resolve().then(() => {
        if (requestIdRef.current !== requestId) return
        setState({ phase: 'loading' })
        setPreview({ kind: 'none' })
        setView('original')
        releasePreviewUrl()
        getDocumentById(requestedDocId)
          .then((doc) => {
            if (requestIdRef.current !== requestId) return
            setState({ phase: 'loaded', doc })
            // Preview only when the archive holds the source. A preview
            // failure must NOT degrade the dialog — the parsed text still
            // renders — so it settles into its own branch, never the error.
            if (!doc.has_original_file) return
            setPreview({ kind: 'loading' })
            fetchDocumentSourceBlob(requestedDocId)
              .then((source) => {
                if (requestIdRef.current !== requestId) return
                const mode = previewModeFor(source.mediaType)
                if (!mode) {
                  setPreview({ kind: 'none' })
                  return
                }
                releasePreviewUrl()
                const url = URL.createObjectURL(source.blob)
                previewUrlRef.current = url
                setPreview({ kind: 'ready', source, url, mode })
              })
              .catch(() => {
                if (requestIdRef.current !== requestId) return
                setPreview({ kind: 'failed' })
              })
          })
          .catch((error) => {
            if (requestIdRef.current === requestId) {
              setState({ phase: 'error', message: errorMessage(error) })
            }
          })
      })
    },
    [releasePreviewUrl]
  )

  useEffect(() => {
    if (!open || !docId) return
    fetchContent(docId)
  }, [open, docId, fetchContent])

  // The dialog may unmount while a preview fetch is in flight; drop the URL.
  useEffect(() => {
    return () => releasePreviewUrl()
  }, [releasePreviewUrl])

  const handleCopy = useCallback(async () => {
    if (state.phase !== 'loaded' || state.doc.content === null) return
    const result = await copyToClipboard(state.doc.content)
    if (result.success) {
      toast.success(t('documentPanel.documentContent.copySuccess'))
    } else {
      toast.error(t('documentPanel.documentContent.copyFailed'))
    }
  }, [state, t])

  // Download the archived pre-parse source through the API (the axios
  // interceptor attaches the auth token a bare <a href> could not), then
  // hand the Blob to the browser as a regular download.
  const handleDownload = useCallback(async () => {
    if (!docId) return
    try {
      const blob = await downloadDocumentSource(docId)
      const url = URL.createObjectURL(blob)
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = docTitle || docId
      document.body.appendChild(anchor)
      anchor.click()
      anchor.remove()
      URL.revokeObjectURL(url)
    } catch (error) {
      toast.error(
        t('documentPanel.documentContent.downloadFailed', {
          error: errorMessage(error)
        })
      )
    }
  }, [docId, docTitle, t])

  const handleRetry = useCallback(() => {
    if (docId) fetchContent(docId)
  }, [docId, fetchContent])

  const doc = state.phase === 'loaded' ? state.doc : null
  const content = doc?.content ?? null
  const truncated = content !== null && content.length > MAX_DISPLAY_CHARS
  const displayContent =
    truncated !== false && content !== null ? content.slice(0, MAX_DISPLAY_CHARS) : (content ?? '')

  const previewReady = preview.kind === 'ready'
  const showParsed = content !== null && (view === 'parsed' || !previewReady)

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        className="max-w-3xl"
        onOpenAutoFocus={(e) => {
          e.preventDefault()
          ;(e.currentTarget as HTMLElement | null)?.focus()
        }}
        onCloseAutoFocus={(e) => e.preventDefault()}
      >
        <DialogHeader>
          <DialogTitle className="break-all pr-8">{docTitle || docId || ''}</DialogTitle>
          <DialogDescription className="break-all">{docId}</DialogDescription>
        </DialogHeader>

        {state.phase === 'loading' && (
          <div className="flex items-center justify-center gap-2 py-10 text-muted-foreground">
            <LoaderIcon className="size-4 animate-spin" />
            <span className="text-sm">{t('documentPanel.documentContent.loading')}</span>
          </div>
        )}

        {state.phase === 'error' && (
          <div className="flex flex-col items-center gap-3 py-6">
            <div className="text-sm text-red-600 dark:text-red-400">
              {t('documentPanel.documentContent.loadFailed', { error: state.message })}
            </div>
            <Button type="button" variant="outline" size="sm" onClick={handleRetry}>
              {t('documentPanel.documentContent.retry')}
            </Button>
          </div>
        )}

        {state.phase === 'loaded' && (
          <>
            {/* View switch (original preview vs parsed text) + download, only
                when there is something to switch between. */}
            {(previewReady || preview.kind === 'loading') && content !== null && (
              <div className="flex items-center justify-between">
                <div className="flex gap-1">
                  <Button
                    type="button"
                    variant={view === 'original' ? 'secondary' : 'ghost'}
                    size="sm"
                    onClick={() => setView('original')}
                  >
                    <FileTextIcon className="mr-1 h-4 w-4" />
                    {t('documentPanel.documentContent.viewOriginal')}
                  </Button>
                  <Button
                    type="button"
                    variant={view === 'parsed' ? 'secondary' : 'ghost'}
                    size="sm"
                    onClick={() => setView('parsed')}
                  >
                    {t('documentPanel.documentContent.viewParsed')}
                  </Button>
                </div>
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={handleDownload}
                  tooltip={t('documentPanel.documentContent.downloadTooltip')}
                  aria-label={t('documentPanel.documentContent.downloadTooltip')}
                >
                  <DownloadIcon className="mr-1 h-4 w-4" />
                  {t('documentPanel.documentContent.downloadButton')}
                </Button>
              </div>
            )}
            {/* Download-only header row: archive exists but no renderable
                preview (docx/txt) or no parsed text to switch to. */}
            {doc?.has_original_file && !previewReady && preview.kind !== 'loading' && (
              <div className="flex justify-end">
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={handleDownload}
                  tooltip={t('documentPanel.documentContent.downloadTooltip')}
                  aria-label={t('documentPanel.documentContent.downloadTooltip')}
                >
                  <DownloadIcon className="mr-1 h-4 w-4" />
                  {t('documentPanel.documentContent.downloadButton')}
                </Button>
              </div>
            )}

            {/* The archived original, rendered by the browser (PDF iframe /
                image img). While the preview is in flight the dialog shows
                the loading row; a failed preview falls through to the parsed
                text below. */}
            {view === 'original' && preview.kind === 'loading' && (
              <div className="flex items-center justify-center gap-2 py-10 text-muted-foreground">
                <LoaderIcon className="size-4 animate-spin" />
                <span className="text-sm">{t('documentPanel.documentContent.loadingPreview')}</span>
              </div>
            )}
            {view === 'original' && preview.kind === 'ready' && (
              <div className="rounded-md border bg-muted/30">
                {preview.mode === 'pdf' ? (
                  <iframe
                    src={preview.url}
                    title={docTitle || docId || ''}
                    className="h-[65vh] w-full"
                    // NO sandbox attribute. Chrome's PDF viewer refuses to
                    // run inside ANY sandboxed frame loading a blob: URL —
                    // with or without allow-same-origin (Chrome 137+ blocks
                    // both: "此页面已被 Chrome 屏蔽"). The content here is
                    // memory-resident bytes we fetched from the same-origin
                    // API, not attacker-controlled cross-site content, and
                    // the PDFium viewer does not execute PDF-embedded JS;
                    // untrusted-content sanitization lives in the parsed-text
                    // renderer (rehype-sanitize), not here.
                  />
                ) : (
                  <div className="flex max-h-[65vh] justify-center overflow-y-auto p-3">
                    <img
                      src={preview.url}
                      alt={docTitle || docId || ''}
                      className="max-h-full max-w-full object-contain"
                    />
                  </div>
                )}
              </div>
            )}

            {showParsed && (
              <div className="relative rounded-md border bg-muted/30">
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  className="absolute top-2 right-2 z-10 size-7 bg-background/80 hover:bg-accent"
                  onClick={handleCopy}
                  tooltip={t('documentPanel.documentContent.copyTooltip')}
                  side="left"
                  aria-label={t('documentPanel.documentContent.copyTooltip')}
                >
                  <CopyIcon className="h-4 w-4" />
                </Button>
                <div className="max-h-[60vh] overflow-y-auto p-3 pr-12">
                  <pre className="whitespace-pre-wrap break-words text-sm">{displayContent}</pre>
                </div>
                {truncated && (
                  <div className="border-t px-3 py-2 text-xs text-muted-foreground">
                    {t('documentPanel.documentContent.truncatedNotice', {
                      limit: MAX_DISPLAY_CHARS
                    })}
                  </div>
                )}
              </div>
            )}

            {content === null && !(view === 'original' && previewReady) && (
              <div className="py-6 text-center text-sm text-muted-foreground">
                {t('documentPanel.documentContent.notAvailable')}
                {doc?.status ? (
                  <div className="mt-1 text-xs">
                    {t('documentPanel.documentContent.status', { status: doc.status })}
                  </div>
                ) : null}
              </div>
            )}
          </>
        )}
      </DialogContent>
    </Dialog>
  )
}

export default DocumentContentDialog
