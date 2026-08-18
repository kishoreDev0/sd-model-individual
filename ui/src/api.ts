import type {
  CycleReport, CycleRow, FireReport, Health, Scan, Status, TaxReport,
} from './types'

export class ApiError extends Error {
  constructor(message: string, readonly status: number) {
    super(message)
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(path, {
    ...init,
    headers: init?.body ? { 'content-type': 'application/json' } : undefined,
  })
  const text = await response.text()
  let body: unknown
  try {
    body = text ? JSON.parse(text) : null
  } catch {
    throw new ApiError(`${path} returned non-JSON (${response.status})`, response.status)
  }
  if (!response.ok) {
    const detail = (body as { detail?: string } | null)?.detail
    throw new ApiError(detail ?? `${path} failed (${response.status})`, response.status)
  }
  return body as T
}

export const api = {
  health: () => request<Health>('/health'),
  status: () => request<Status>('/status'),
  scan: () => request<Scan>('/scan', { method: 'POST' }),
  tax: () => request<TaxReport>('/tax/report'),
  cycles: () => request<{ cycles: CycleRow[] }>('/cycles'),

  dryRunCycle: () => request<CycleReport>('/cycle/dry-run', { method: 'POST' }),

  decide: (id: string, payload: {
    approve: boolean
    decided_by: string
    note?: string
    result?: Record<string, string> | null
  }) =>
    request<{ id: string; status: string; decided_by: string }>(
      `/approvals/${id}`, { method: 'POST', body: JSON.stringify(payload) },
    ),

  // Deliberately requires the exact phrase; the server rejects anything else.
  fireKillSwitch: (fired_by: string, reason: string) =>
    request<FireReport>('/killswitch/fire', {
      method: 'POST',
      body: JSON.stringify({ fired_by, reason, confirm: 'FIRE-THE-KILL-SWITCH' }),
    }),

  recordOffer: (record: Record<string, unknown>) =>
    request<{ record: { id: string } }>('/admin/manual-offers/capital_yield', {
      method: 'POST', body: JSON.stringify(record),
    }),
}

// There is intentionally no `executeLive` here. Live execution is CLI-only and
// no HTTP route exists for it — see tests/test_api.py.
