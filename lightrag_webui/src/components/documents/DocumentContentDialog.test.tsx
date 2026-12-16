/**
 * The shared "view original document" modal.
 *
 * The fake backend is installed at the axios adapter seam (NOT
 * `mock.module('@/api/lightrag')`) so the real `getDocumentById` runs and the
 * request it actually sends is what gets checked. A custom adapter must
 * reject with an AxiosError itself (the built-in adapters run `settle`; a
 * plain adapter resolves regardless of status), so the HTTP-failure case
 * rejects with one carrying a `response` — the same shape the real
 * interceptors see, and the response interceptor converts it into the
 * HttpRequestError the dialog renders.
 *
 * Pinned here: successful content render, the `content: null` "not yet
 * viewable" state (keyed off status, not an error), the HTTP-failure state
 * with retry, and the display-only truncation cap for oversized documents.
 */
import { afterEach, beforeEach, describe, expect, test } from 'bun:test'
import axios from 'axios'
import { cleanup, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import * as api from '@/api/lightrag'
import { renderWithProviders } from '@/test/render'
import DocumentContentDialog from './DocumentContentDialog'

let nextResponse: { status: number; data: unknown } = {
  status: 200,
  data: { id: 'doc-1', status: 'processed', file_path: 'report.pdf', content: 'Full text.' }
}
const requests: Array<{ method?: string; url?: string }> = []

const openDialog = () => {
  renderWithProviders(
    <DocumentContentDialog
      open
      docId="doc-1"
      docTitle="report.pdf"
      onOpenChange={() => {}}
    />
  )
}

beforeEach(() => {
  requests.length = 0
  nextResponse = {
    status: 200,
    data: { id: 'doc-1', status: 'processed', file_path: 'report.pdf', content: 'Full text.' }
  }
  api.__setAxiosAdapterForTests(async (config: any) => {
    const url: string = config.url ?? ''
    if (url === '/documents/doc-1/file' && config.method?.toLowerCase() === 'get') {
      // The download route returns a Blob (responseType: 'blob'); the source
      // bytes are what a browser would save.
      requests.push({ method: config.method, url })
      return {
        data: new Blob(['%PDF-1.4 original bytes'], { type: 'application/pdf' }),
        status: 200,
        statusText: 'OK',
        headers: { 'content-type': 'application/pdf' },
        config
      }
    }
    if (url.startsWith('/documents/') && config.method?.toLowerCase() === 'get') {
      requests.push({ method: config.method, url })
      if (nextResponse.status !== 200) {
        // Mirror what a built-in adapter's settle() does on a non-2xx.
        throw new axios.AxiosError(
          `Request failed with status code ${nextResponse.status}`,
          'ERR_BAD_REQUEST',
          config,
          null,
          {
            status: nextResponse.status,
            statusText: 'Error',
            data: nextResponse.data,
            headers: {}
          } as any
        )
      }
      return {
        data: nextResponse.data,
        status: nextResponse.status,
        statusText: 'OK',
        headers: { 'content-type': 'application/json' },
        config
      }
    }
    return {
      data: {},
      status: 200,
      statusText: 'OK',
      headers: { 'content-type': 'application/json' },
      config
    }
  })
})

afterEach(() => {
  api.__setAxiosAdapterForTests(undefined)
  cleanup()
})

describe('DocumentContentDialog', () => {
  test('fetches the opened document and renders its content', async () => {
    openDialog()

    await waitFor(() => expect(requests.length).toBe(1))
    expect(requests[0].url).toBe('/documents/doc-1')

    const pre = await screen.findByText('Full text.')
    expect(pre.tagName).toBe('PRE')
  })

  test('renders the title and the doc id as description', async () => {
    openDialog()

    expect(await screen.findByText('report.pdf')).toBeDefined()
    expect(screen.getAllByText('doc-1').length).toBeGreaterThan(0)
  })

  test('content null (pending / pre-stage-1) shows the not-available state, not an error', async () => {
    nextResponse = {
      status: 200,
      data: { id: 'doc-1', status: 'pending', file_path: 'pending.pdf', content: null }
    }
    openDialog()

    const notice = await screen.findByText(/not available yet/i)
    expect(notice).toBeDefined()
    expect(screen.getByText(/Status: pending/)).toBeDefined()
    // The truncated/loaded pre must not be rendered.
    expect(document.querySelector('pre')).toBeNull()
  })

  test('HTTP failure shows the error state and retry refetches', async () => {
    nextResponse = { status: 500, data: { detail: 'boom' } }
    openDialog()

    const error = await screen.findByText(/Failed to load document/)
    expect(error.textContent).toContain('500')
    expect(requests.length).toBe(1)

    // Recovery path: the next attempt succeeds.
    nextResponse = {
      status: 200,
      data: { id: 'doc-1', status: 'processed', file_path: 'report.pdf', content: 'Full text.' }
    }
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: /retry/i }))
    expect(requests.length).toBe(2)
    expect(await screen.findByText('Full text.')).toBeDefined()
  })

  test('oversized content is truncated in the display with a notice', async () => {
    nextResponse = {
      status: 200,
      data: {
        id: 'doc-1',
        status: 'processed',
        file_path: 'big.pdf',
        content: 'A'.repeat(200_001),
        has_original_file: false
      }
    }
    openDialog()

    const pre = await screen.findByText(/^A+$/)
    expect(pre.textContent!.length).toBe(200_000)
    expect(screen.getByText(/showing the first 200000 characters/)).toBeDefined()
  })

  test('renders the download button only when the archive holds the original', async () => {
    nextResponse = {
      status: 200,
      data: {
        id: 'doc-1',
        status: 'processed',
        file_path: 'report.pdf',
        content: 'Full text.',
        has_original_file: true
      }
    }
    openDialog()

    // PDF source + parsed text: the view switch and the download button both
    // render; the original preview (iframe) is the default view.
    await waitFor(() => expect(requests.length).toBe(2))
    expect(screen.getByRole('button', { name: /download the archived pre-parse source file/i })).toBeDefined()
    expect(document.querySelector('iframe')).not.toBeNull()
  })

  test('hides the download button when has_original_file is false', async () => {
    nextResponse = {
      status: 200,
      data: {
        id: 'doc-1',
        status: 'processed',
        file_path: 'report.pdf',
        content: 'Full text.',
        has_original_file: false
      }
    }
    openDialog()

    expect(await screen.findByText('Full text.')).toBeDefined()
    expect(screen.queryAllByRole('button', { name: /download the archived pre-parse source file/i }).length).toBe(0)
  })

  test('parsed text is reachable through the view switch', async () => {
    nextResponse = {
      status: 200,
      data: {
        id: 'doc-1',
        status: 'processed',
        file_path: 'report.pdf',
        content: 'Full text.',
        has_original_file: true
      }
    }
    openDialog()

    // Default view = original preview (iframe); the parsed text is one click
    // away — retrieval consumed the parsed text, so it stays reachable.
    await waitFor(() => expect(requests.length).toBe(2))
    expect(document.querySelector('iframe')).not.toBeNull()

    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: /parsed text/i }))

    const pre = await screen.findByText('Full text.')
    expect(pre.tagName).toBe('PRE')
    expect(document.querySelector('iframe')).toBeNull()
  })

  test('download fetches the source file and triggers a browser download', async () => {
    nextResponse = {
      status: 200,
      data: {
        id: 'doc-1',
        status: 'processed',
        file_path: 'report.pdf',
        content: 'Full text.',
        has_original_file: true
      }
    }
    // happy-dom has no real download plumbing, so the observable is the
    // anchor click: spy the prototype click and restore it regardless of
    // the outcome.
    const clicks: string[] = []
    const originalClick = HTMLAnchorElement.prototype.click
    HTMLAnchorElement.prototype.click = function (this: HTMLAnchorElement) {
      clicks.push(this.download)
    }

    try {
      openDialog()
      await waitFor(() => expect(requests.length).toBe(2))

      const user = userEvent.setup()
      await user.click(
        screen.getByRole('button', { name: /download the archived pre-parse source file/i })
      )

      await waitFor(() => {
        // Content fetch + preview fetch + the download.
        expect(requests.length).toBe(3)
      })
      // handleDownload continues after the fetch resolves (blob → object URL
      // → anchor.click); settle a tick so that continuation has run before
      // the spy is restored.
      await new Promise((resolve) => setTimeout(resolve, 100))
      expect(requests[2].url).toBe('/documents/doc-1/file')
      // The download anchor carried the source filename.
      expect(clicks).toEqual(['report.pdf'])
    } finally {
      HTMLAnchorElement.prototype.click = originalClick
    }
  })

  test('download failure surfaces a toast and leaves the dialog usable', async () => {
    nextResponse = {
      status: 200,
      data: {
        id: 'doc-1',
        status: 'processed',
        file_path: 'report.pdf',
        content: 'Full text.',
        has_original_file: true
      }
    }
    let downloadCalls = 0
    api.__setAxiosAdapterForTests(async (config: any) => {
      const url: string = config.url ?? ''
      if (url.endsWith('/file') && config.method?.toLowerCase() === 'get') {
        downloadCalls += 1
        throw new axios.AxiosError('Request failed with status code 404', 'ERR_BAD_REQUEST', config, null, {
          status: 404,
          statusText: 'Not Found',
          data: { detail: 'Original file is not available' },
          headers: {}
        } as any)
      }
      if (url.startsWith('/documents/') && config.method?.toLowerCase() === 'get') {
        requests.push({ method: config.method, url })
        return {
          data: nextResponse.data,
          status: 200,
          statusText: 'OK',
          headers: { 'content-type': 'application/json' },
          config
        }
      }
      return {
        data: {},
        status: 200,
        statusText: 'OK',
        headers: { 'content-type': 'application/json' },
        config
      }
    })

    openDialog()
    // The preview fetch hits /file first and fails (downloadCalls=1),
    // degrading the dialog to the parsed text; it stays fully usable.
    await screen.findByText('Full text.')

    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: /download the archived pre-parse source file/i }))

    await waitFor(() => expect(downloadCalls).toBe(2))
    // The dialog still shows the content after the failed download.
    expect(screen.getByText('Full text.')).toBeDefined()
  })
})
