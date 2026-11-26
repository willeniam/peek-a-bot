// ロボットなしで試すためのモック
// 作業開始 → 途中で USB が抜けて止まる → 会場の人に頼む → 返事が来る → やり直す → 正常に終わる
import type { Action, Card, Feed, RobotState, Source } from './types'

const TASK = 'pick'
const SECONDS = 20

const hhmm = (d = new Date()) =>
  `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`

export class MockSource implements Source {
  private state: RobotState = 'idle'
  private startedAt = 0
  private failAt: number | null = null  // 動き出して何秒で止めるか
  private runsToday = 2
  private alertsToday = 0
  private card?: Card
  private note?: string
  private noteUntil = 0
  private timers: number[] = []

  constructor() {
    // 開いてすぐは待機。3 秒後に作業開始、8 秒目で失敗する
    this.later(3000, () => this.start(8))
  }

  // 電話側の画面から呼ぶ
  injectFailure() {
    if (this.state === 'running') this.fail()
  }
  startRun() {
    if (this.state !== 'running') this.start(null)
  }

  async feed(): Promise<Feed> {
    const now = Date.now()
    const elapsed = this.state === 'running' ? Math.floor((now - this.startedAt) / 1000) : undefined
    if (this.state === 'running' && elapsed !== undefined) {
      if (this.failAt !== null && elapsed >= this.failAt) this.fail()
      else if (elapsed >= SECONDS) this.finish()
    }
    return {
      robot: {
        name: 'SO-101',
        state: this.state,
        task: this.state === 'running' || this.state === 'error' ? TASK : undefined,
        elapsed: this.state === 'running' ? elapsed : undefined,
        seconds: SECONDS,
        runsToday: this.runsToday,
        alertsToday: this.alertsToday,
      },
      card: this.card,
      note: now < this.noteUntil ? this.note : undefined,
    }
  }

  async act(cardId: string | null, actionId: string): Promise<void> {
    if (cardId && this.card && cardId !== this.card.id) return  // 古いカードへの操作は無視
    switch (actionId) {
      case 'ask_staff':
        this.card = undefined
        this.say('Asked venue staff on Telegram')
        this.later(6000, () => this.staffReply())
        break
      case 'retry':
        this.card = undefined
        this.say('Retrying...')
        this.later(1500, () => this.start(null))
        break
      case 'stop':
        this.card = undefined
        if (this.state === 'running') {
          this.state = 'done'
          this.say('Stopped. Arm returned to rest')
        }
        break
      case 'estop':
        this.card = undefined
        if (this.state === 'running') {
          this.state = 'frozen'
          this.say('E-STOP: arm frozen in place')
        }
        break
      case 'thanks':
        this.card = undefined
        this.say('Sent "Thanks!" to the group')
        break
      case 'dismiss':
        this.card = undefined
        break
    }
  }

  // ---- 台本 ----
  private start(failAt: number | null) {
    this.state = 'running'
    this.startedAt = Date.now()
    this.failAt = failAt
  }

  private finish() {
    this.state = 'done'
    this.runsToday += 1
    this.say(`${TASK} finished OK`)
  }

  private fail() {
    this.state = 'error'
    this.runsToday += 1
    this.alertsToday += 1
    this.card = {
      id: `alert-${Date.now()}`,
      kind: 'alert',
      time: hhmm(),
      title: `SO-101 stopped (${TASK})`,
      body: 'Likely cause: robot USB cable unplugged',
      actions: actions(['ask_staff', 'Ask venue staff'], ['retry', 'Retry now'], ['dismiss', 'Dismiss']),
    }
  }

  private staffReply() {
    this.card = {
      id: `msg-${Date.now()}`,
      kind: 'message',
      time: hhmm(),
      title: 'Venue staff',
      body: 'Plugged the USB back in. Try again?',
      actions: actions(['retry', 'Retry now'], ['thanks', 'Thanks!'], ['dismiss', 'Dismiss']),
    }
  }

  private say(text: string) {
    this.note = text
    this.noteUntil = Date.now() + 5000
  }

  private later(ms: number, fn: () => void) {
    this.timers.push(window.setTimeout(fn, ms))
  }
}

function actions(...pairs: [string, string][]): Action[] {
  return pairs.map(([id, label]) => ({ id, label }))
}
