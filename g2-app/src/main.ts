import { waitForEvenAppBridge } from '@evenrealities/even_hub_sdk'
import { Glasses, screenFor, type Screen } from './glasses'
import { HttpSource } from './http'
import { MockSource } from './mock'
import type { Feed, Source } from './types'

const POLL_MS = 1000
const KEY_URL = 'bridgeUrl'
const KEY_TOKEN = 'bridgeToken'

const bridge = await waitForEvenAppBridge()
const glasses = new Glasses(bridge)

// 保存: Even アプリの保存と、WebView の localStorage の両方に書く
async function save(key: string, value: string) {
  try { localStorage.setItem(key, value) } catch {}
  await withTimeout(bridge.setLocalStorage(key, value), 1500).catch(() => false)
}
async function load(key: string): Promise<string> {
  const v = await withTimeout(bridge.getLocalStorage(key), 1500).catch(() => '')
  if (v) return v
  try { return localStorage.getItem(key) || '' } catch { return '' }
}
function withTimeout<T>(p: Promise<T>, ms: number): Promise<T> {
  return Promise.race([p, new Promise<T>((_, reject) => setTimeout(() => reject(new Error('timeout')), ms))])
}

// ---- スマホ側の画面（つなぎ先の設定・グラスと同じ内容・モックの操作） ----
const app = document.getElementById('app')!
app.innerHTML = `
  <div class="wrap">
    <div class="settings-row">
      <div id="conn-summary" class="dim"></div>
      <button type="button" id="btn-settings" hidden>Settings</button>
    </div>
    <form id="conn" class="conn">
      <div class="label">Relay URL and token</div>
      <input id="in-url" placeholder="http://192.168.x.x:8787" autocomplete="off" />
      <input id="in-token" placeholder="G2_TOKEN" autocomplete="off" />
      <div class="buttons">
        <button type="submit">Connect</button>
        <button type="button" id="btn-demo">Demo mode (no robot)</button>
      </div>
      <div id="conn-state" class="dim"></div>
    </form>
    <div class="label">Glasses display (mirror)</div>
    <div class="screen">
      <pre id="mirror" class="mirror">Starting...</pre>
      <ol id="mirror-actions" class="mirror-actions"></ol>
    </div>
    <div id="glasses-state" class="dim"></div>
    <div id="mock-box" hidden>
      <div class="label">Demo robot</div>
      <div class="buttons">
        <button id="btn-run">Start a run</button>
        <button id="btn-fail">Make it fail</button>
      </div>
    </div>
  </div>`

const $ = <T extends HTMLElement>(id: string) => document.getElementById(id) as T
const inUrl = $<HTMLInputElement>('in-url')
const inToken = $<HTMLInputElement>('in-token')
glasses.onStatus = msg => { $('glasses-state').textContent = msg }

let source: Source
let mock: MockSource | null = null
let connected = false

function setSettingsOpen(open: boolean) {
  $('conn').hidden = !open
  $('btn-settings').hidden = open
}
$('btn-settings').onclick = () => setSettingsOpen(true)

function useMock() {
  mock = new MockSource()
  source = mock
  connected = false
  $('mock-box').hidden = false
  $('conn-state').textContent = 'Demo mode: a simulated robot, nothing is sent to Telegram.'
  $('conn-summary').textContent = 'Demo mode (no robot)'
}

function useHttp(url: string, token: string) {
  mock = null
  source = new HttpSource(url, token)
  connected = false
  $('mock-box').hidden = true
  $('conn-state').textContent = `Connecting to ${url} ...`
  $('conn-summary').textContent = 'Connecting...'
}

$<HTMLFormElement>('conn').onsubmit = async e => {
  e.preventDefault()
  const url = inUrl.value.trim()
  const token = inToken.value.trim()
  if (!url || !token) return
  await save(KEY_URL, url)
  await save(KEY_TOKEN, token)
  useHttp(url, token)
  void tick()
}
$('btn-demo').onclick = async () => {
  await save(KEY_URL, '')
  useMock()
  void tick()
}
$('btn-run').onclick = () => { mock?.startRun(); void tick() }
$('btn-fail').onclick = () => { mock?.injectFailure(); void tick() }

// 開発用: ?bridge=...&token=... で渡されたらそれを使う
// シミュレーターは & 以降を捨てるので、トークンは ?bridge=http://TOKEN@192.168.x.x:8787 の形でも渡せる
const qs = new URLSearchParams(location.search)
const fromQuery = parseBridgeParam(qs.get('bridge'), qs.get('token'))
const savedUrl = fromQuery?.url || (await load(KEY_URL))
const savedToken = fromQuery?.token || (await load(KEY_TOKEN))

function parseBridgeParam(raw: string | null, token: string | null) {
  if (!raw) return null
  try {
    const u = new URL(raw)
    const t = token || decodeURIComponent(u.username)
    u.username = ''
    u.password = ''
    return t ? { url: u.toString().replace(/\/$/, ''), token: t } : null
  } catch {
    return null
  }
}
inUrl.value = savedUrl || ''
inToken.value = savedToken || ''
if (savedUrl && savedToken) useHttp(savedUrl, savedToken)
else useMock()
console.log('[robot-ops] source:', mock ? 'demo (mock)' : savedUrl)

function mirror(s: Screen) {
  $('mirror').textContent = s.text
  const ol = $('mirror-actions')
  ol.innerHTML = ''
  s.actions?.forEach((a, i) => {
    const li = document.createElement('li')
    const b = document.createElement('button')
    b.textContent = a.label
    b.onclick = () => void pick(i)  // スマホからも選べる
    li.appendChild(b)
    ol.appendChild(li)
  })
}

// ---- 状態 ----
let feed: Feed | null = null
let screen: Screen | null = null
let controlsOpen = false
let failures = 0

async function tick() {
  try {
    feed = await source.feed()
    if (!mock && (!connected || failures > 0)) {
      $('conn-state').textContent = 'Connected.'
      $('conn-summary').textContent = 'Connected to the relay'
      if (!connected) setSettingsOpen(false)
      connected = true
    }
    failures = 0
  } catch (e) {
    failures += 1
    console.error('feed', e)
    if (failures < 3) return
    $('conn-state').textContent = `Cannot reach the robot PC: ${(e as Error).message}`
    $('conn-summary').textContent = `Cannot reach the relay: ${(e as Error).message}`
    feed = {
      robot: { name: 'SO-101', state: 'offline', runsToday: 0, alertsToday: 0 },
      note: 'Cannot reach the robot PC',
    }
  }
  if (feed.card) controlsOpen = false
  screen = screenFor(feed, controlsOpen && feed.robot.state !== 'offline')
  mirror(screen)
  await glasses.show(screen)
}

async function pick(index: number) {
  const s = screen
  const action = s?.actions?.[index]
  if (!s || !action) return
  controlsOpen = false
  if (action.id !== 'back') {
    try {
      await source.act(s.cardId, action.id)
    } catch (e) {
      console.error('act', e)
    }
  }
  await tick()
}

glasses.listen({
  onTap: () => {
    if (feed && !feed.card && feed.robot.state === 'running') {
      controlsOpen = true
      void tick()
    }
  },
  onPick: index => void pick(index),
  onExit: () => void bridge.shutDownPageContainer(1),
})

await tick()
setInterval(() => void tick(), POLL_MS)
