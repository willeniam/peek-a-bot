// グラスへの表示とタップの受け取り
// 画面は 576x288。ふだんは文字だけ、カードや操作のときは「文字＋選択肢リスト」に作り直す
import {
  CreateStartUpPageContainer,
  RebuildPageContainer,
  type EvenAppBridge,
  ListContainerProperty,
  ListItemContainerProperty,
  OsEventTypeList,
  TextContainerProperty,
  TextContainerUpgrade,
} from '@evenrealities/even_hub_sdk'
import type { Action, Feed } from './types'

const W = 576
const H = 288
const TEXT_ID = 1
const LIST_ID = 2
const TEXT_NAME = 'main'
const LIST_NAME = 'actions'

// ロボットを止める操作（ふだんの画面でタップすると出す）
const CONTROLS: Action[] = [
  { id: 'stop', label: 'Stop (return to rest)' },
  { id: 'estop', label: 'Emergency stop' },
  { id: 'back', label: 'Back' },
]

// 止まっているときの操作
const IDLE_CONTROLS: Action[] = [
  { id: 'retry', label: 'Run last task again' },
  { id: 'back', label: 'Back' },
]

const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? '' : 's'}`

export type Screen ={ text: string; actions: Action[] | null; cardId: string | null }

export function screenFor(feed: Feed, controlsOpen: boolean): Screen {
  const r = feed.robot
  if (feed.card) {
    const c = feed.card
    const head = c.kind === 'alert' ? `! ${c.time}  ${c.title}` : `@ ${c.time}  ${c.title}`
    const body = c.kind === 'message' ? `"${c.body}"` : c.body
    return { text: `${head}\n${body}`, actions: c.actions, cardId: c.id }
  }
  const lines = [`${r.name}   ${stateLabel(feed)}`]
  if (r.state === 'running' && r.task) {
    lines.push(`${r.task}   ${r.elapsed ?? 0}s / ${r.seconds ?? '?'}s`)
  }
  lines.push(`Today: ${plural(r.runsToday, 'run')}, ${plural(r.alertsToday, 'alert')}`)
  if (controlsOpen) {
    const acts = r.state === 'running' ? CONTROLS : IDLE_CONTROLS
    return { text: lines.join('\n'), actions: acts, cardId: null }
  }
  lines.push('')
  lines.push(feed.note ? `> ${feed.note}` : '')
  lines.push('Tap: controls   Double-tap: exit')
  return { text: lines.join('\n'), actions: null, cardId: null }
}

function stateLabel(feed: Feed): string {
  switch (feed.robot.state) {
    case 'idle': return 'IDLE'
    case 'starting': return 'STARTING'
    case 'running': return 'RUNNING'
    case 'done': return 'IDLE (last run OK)'
    case 'error': return 'STOPPED (error)'
    case 'frozen': return 'E-STOPPED'
    case 'offline': return 'OFFLINE'
  }
}

export type GlassesInput = {
  onTap: () => void                 // ふだんの画面でのタップ
  onPick: (index: number) => void   // リストで選んでタップ
  onExit: () => void
}

export class Glasses {
  private layoutKey = ''
  private lastText = ''
  private queue: Promise<unknown> = Promise.resolve()

  onStatus: (msg: string) => void = () => {}

  constructor(private bridge: EvenAppBridge) {}

  // 1 回目は createStartUpPageContainer、以降は作り直しか文字の差し替え
  show(s: Screen) {
    this.queue = this.queue.then(() => this.apply(s)).catch(e => {
      console.error('glasses', e)
      this.onStatus(`Glasses error: ${e instanceof Error ? e.message : String(e)}`)
    })
    return this.queue
  }

  private async apply(s: Screen) {
    const key = s.actions ? `list:${s.cardId}:${s.actions.map(a => a.id).join(',')}` : 'text'
    if (key !== this.layoutKey) {
      const page = buildPage(s)
      if (this.layoutKey === '') {
        this.onStatus('Glasses: creating the first page...')
        const res = await this.bridge.createStartUpPageContainer(new CreateStartUpPageContainer(page))
        // 0 = 成功, 1 = 不正, 2 = 大きすぎ, 3 = メモリ不足。失敗なら次の tick でやり直す
        this.onStatus(res === 0 ? 'Glasses: OK' : `Glasses: first page failed (code ${res})`)
        if (res !== 0) return
      } else {
        const ok = await this.bridge.rebuildPageContainer(new RebuildPageContainer(page))
        if (!ok) this.onStatus('Glasses: rebuild failed')
      }
      this.layoutKey = key
      this.lastText = s.text
      return
    }
    if (s.text !== this.lastText) {
      await this.bridge.textContainerUpgrade(
        new TextContainerUpgrade({ containerID: TEXT_ID, containerName: TEXT_NAME, content: s.text }),
      )
      this.lastText = s.text
    }
  }

  listen(input: GlassesInput) {
    return this.bridge.onEvenHubEvent(event => {
      const sys = typeOf(event.sysEvent)
      const text = typeOf(event.textEvent)
      const list = typeOf(event.listEvent)
      // ダブルタップはどの画面でもアプリを閉じる
      if ([sys, text, list].includes(OsEventTypeList.DOUBLE_CLICK_EVENT)) {
        input.onExit()
        return
      }
      if (list === OsEventTypeList.CLICK_EVENT) {
        // 0 番目は protobuf で省かれて undefined になる
        input.onPick(event.listEvent?.currentSelectItemIndex ?? 0)
        return
      }
      if (sys === OsEventTypeList.CLICK_EVENT || text === OsEventTypeList.CLICK_EVENT) {
        input.onTap()
      }
    })
  }
}

// CLICK_EVENT は 0 なので、届いた中身では eventType が省かれる。中身があるときだけ CLICK とみなす
function typeOf(envelope?: { eventType?: OsEventTypeList }): OsEventTypeList | null {
  if (!envelope) return null
  return envelope.eventType ?? OsEventTypeList.CLICK_EVENT
}

type Page = {
  containerTotalNum: number
  textObject: TextContainerProperty[]
  listObject?: ListContainerProperty[]
}

function buildPage(s: Screen): Page {
  if (!s.actions) {
    return {
      containerTotalNum: 1,
      textObject: [
        new TextContainerProperty({
          xPosition: 0, yPosition: 0, width: W, height: H,
          borderWidth: 0, paddingLength: 8,
          containerID: TEXT_ID, containerName: TEXT_NAME,
          content: s.text, isEventCapture: 1,
        }),
      ],
    }
  }
  const listTop = 128
  return {
    containerTotalNum: 2,
    textObject: [
      new TextContainerProperty({
        xPosition: 0, yPosition: 0, width: W, height: listTop,
        borderWidth: 0, paddingLength: 8,
        containerID: TEXT_ID, containerName: TEXT_NAME,
        content: s.text, isEventCapture: 0,
      }),
    ],
    listObject: [
      new ListContainerProperty({
        xPosition: 0, yPosition: listTop, width: W, height: H - listTop,
        borderWidth: 0, paddingLength: 4,
        containerID: LIST_ID, containerName: LIST_NAME,
        isEventCapture: 1,
        itemContainer: new ListItemContainerProperty({
          itemCount: s.actions.length,
          itemWidth: W - 16,
          isItemSelectBorderEn: 1,
          itemName: s.actions.map(a => a.label),
        }),
      }),
    ],
  }
}
