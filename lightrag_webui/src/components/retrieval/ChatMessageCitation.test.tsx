/**
 * Clickable citation markers in an assistant answer.
 *
 * The `[^n]` footnote markers render as `<sup><a href="#footnote-n"
 * class="footnote-ref">` (utils/remarkFootnotes). The custom `a` component in
 * ChatMessage's markdown components intercepts those: the click opens the
 * original-document dialog for the reference's resolved doc_id. Ordinary
 * links keep the default anchor behavior, and degraded cases (reference
 * without doc_id, unknown citation number) show a toast instead of a dialog.
 *
 * The dialog's fetch is observed at the axios adapter seam — the real
 * `getDocumentById` runs, so the request actually sent is what is asserted.
 * The degraded cases assert on a `toast.info` spy rather than the rendered
 * toast: sonner's <Toaster> mounts at the app-router level, above this
 * component, so no toast DOM exists in a component-scoped render.
 */
import { afterEach, beforeEach, describe, expect, mock, test } from 'bun:test'
import { toast } from 'sonner'
import { cleanup, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import * as api from '@/api/lightrag'
import { renderWithProviders } from '@/test/render'
import { ChatMessage } from './ChatMessage'
import type { MessageWithError } from '@/types/retrieval'

const requests: Array<{ method?: string; url?: string }> = []
// eslint-disable-next-line @typescript-eslint/no-unused-vars
const toastInfoSpy = mock((_message?: unknown, ..._rest: unknown[]) => {})
const originalInfo = toast.info.bind(toast)

beforeEach(() => {
  requests.length = 0
  toastInfoSpy.mockClear()
  toast.info = toastInfoSpy as unknown as typeof toast.info
  api.__setAxiosAdapterForTests(async (config: any) => {
    requests.push({ method: config.method, url: config.url })
    return {
      data: {
        id: 'doc-1',
        status: 'processed',
        file_path: 'report.pdf',
        content: 'Original document body text.'
      },
      status: 200,
      statusText: 'OK',
      headers: { 'content-type': 'application/json' },
      config
    }
  })
})

afterEach(() => {
  toast.info = originalInfo
  api.__setAxiosAdapterForTests(undefined)
  cleanup()
})

const citationMessage = (references: MessageWithError['references']): MessageWithError =>
  ({
    id: 'a1',
    role: 'assistant',
    content: 'An answer with a citation[^1] in it.',
    references
  }) as MessageWithError

const clickCitation = async () => {
  const user = userEvent.setup()
  // remarkFootnotes wraps the anchor in a <sup>; the anchor carries the
  // footnote-ref class.
  const anchors = document.querySelectorAll('sup a.footnote-ref')
  expect(anchors.length).toBe(1)
  await user.click(anchors[0])
}

describe('ChatMessage citation clicks', () => {
  test('opens the original-document dialog for the resolved doc id', async () => {
    renderWithProviders(
      <ChatMessage
        message={citationMessage([{ reference_id: '1', file_path: 'report.pdf', doc_id: 'doc-1' }])}
      />
    )

    await clickCitation()

    await waitFor(() => expect(requests.length).toBe(1))
    expect(requests[0].url).toBe('/documents/doc-1')
    expect(await screen.findByText('Original document body text.')).toBeDefined()
  })

  test('an ordinary https link does not open the dialog', async () => {
    renderWithProviders(
      <ChatMessage
        message={
          {
            id: 'a1',
            role: 'assistant',
            content: 'See [the docs](https://example.com/docs).',
            references: [{ reference_id: '1', file_path: 'report.pdf', doc_id: 'doc-1' }]
          } as MessageWithError
        }
      />
    )

    const user = userEvent.setup()
    const link = await screen.findByText('the docs')
    await user.click(link)

    // The dialog never opened: no fetch went out.
    await new Promise((resolve) => setTimeout(resolve, 100))
    expect(requests.length).toBe(0)
  })

  test('a citation without a resolved doc_id shows a fallback toast, no dialog', async () => {
    renderWithProviders(
      <ChatMessage
        message={citationMessage([{ reference_id: '1', file_path: 'report.pdf' }])}
      />
    )

    await clickCitation()

    await new Promise((resolve) => setTimeout(resolve, 100))
    expect(requests.length).toBe(0)
    expect(toastInfoSpy).toHaveBeenCalledTimes(1)
    expect(String((toastInfoSpy.mock.calls[0] as unknown[])[0])).toContain(
      'Reference source unavailable'
    )
  })

  test('a citation number absent from the references shows the not-found toast', async () => {
    renderWithProviders(
      <ChatMessage
        message={citationMessage([{ reference_id: '2', file_path: 'other.pdf', doc_id: 'doc-2' }])}
      />
    )

    await clickCitation()

    await new Promise((resolve) => setTimeout(resolve, 100))
    expect(requests.length).toBe(0)
    expect(toastInfoSpy).toHaveBeenCalledTimes(1)
    expect(String((toastInfoSpy.mock.calls[0] as unknown[])[0])).toContain('No matching reference found')
  })

  test('a message without references (restored history) shows the not-found toast', async () => {
    renderWithProviders(<ChatMessage message={citationMessage(undefined)} />)

    await clickCitation()

    await new Promise((resolve) => setTimeout(resolve, 100))
    expect(requests.length).toBe(0)
    expect(toastInfoSpy).toHaveBeenCalledTimes(1)
    expect(String((toastInfoSpy.mock.calls[0] as unknown[])[0])).toContain('No matching reference found')
  })
})
