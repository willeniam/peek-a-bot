// G2 に渡す「今の様子」

export type RobotState = 'idle' | 'starting' | 'running' | 'done' | 'error' | 'frozen' | 'offline'

export interface Action {
  id: string
  label: string  // グラスに出す文字
}

export interface Card {
  id: string                 // 変わったら画面を作り直す
  kind: 'alert' | 'message'  // ロボットの警告 / グループの人の発言
  time: string               // 'HH:MM'
  title: string
  body: string
  actions: Action[]
}

export interface Feed {
  robot: {
    name: string
    state: RobotState
    task?: string
    elapsed?: number  // 動き出してからの秒数
    seconds?: number  // 予定の秒数
    runsToday: number
    alertsToday: number
  }
  card?: Card
  note?: string  // 操作のあとの一言（例: Asked venue staff on Telegram）
}

export interface Source {
  feed(): Promise<Feed>
  act(cardId: string | null, actionId: string): Promise<void>
}
