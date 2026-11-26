// bridge.py（ロボット PC）から様子を取ってくる
import type { Feed, Source } from './types'

export class HttpSource implements Source {
  constructor(private baseUrl: string, private token: string) {
    this.baseUrl = baseUrl.replace(/\/+$/, '')
  }

  private headers(): HeadersInit {
    return { Authorization: `Bearer ${this.token}`, 'Content-Type': 'application/json' }
  }

  async feed(): Promise<Feed> {
    const ctrl = new AbortController()
    const timer = setTimeout(() => ctrl.abort(), 4000)
    try {
      const r = await fetch(`${this.baseUrl}/g2/feed`, { headers: this.headers(), signal: ctrl.signal })
      if (r.status === 401) throw new Error('Wrong token')
      if (!r.ok) throw new Error(`HTTP ${r.status}`)
      return (await r.json()) as Feed
    } finally {
      clearTimeout(timer)
    }
  }

  async act(cardId: string | null, actionId: string): Promise<void> {
    await fetch(`${this.baseUrl}/g2/act`, {
      method: 'POST',
      headers: this.headers(),
      body: JSON.stringify({ cardId, actionId }),
    })
  }
}
