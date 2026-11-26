"""ロボット PC で動かす橋渡し

  - server.py（SO-101 の展示アプリ）の /api/robot/status を 1 秒ごとに見る
  - エラーで止まったら、原因の見当をつけて Telegram のグループに知らせる
  - G2 での操作（やり直す・止める）を server.py に送る
  判断の中身は relay/core.py（Lambda と同じもの）

動かし方は 2 通り:
  python robot/bridge.py --relay     Lambda の中継につなぐ（本番。G2 はどこからでも見られる）
  python robot/bridge.py             PC だけで動かす（G2 は同じ Wi-Fi から http://<PC の IP>:8787）
  --mock を付けると、ロボットなしで動いたふりをする（最初の作業は 8 秒目で止まる）
  python robot/bridge.py --find-chat  ボットが見たグループの chat_id と、送った人の user ID を出す
設定: リポジトリ直下の .env（.env.example を写して書く）
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "relay"))
import core  # noqa: E402

POLL = 1.0  # server.py を見る間隔（秒）


def log(msg):
    print(f"{datetime.now():%H:%M:%S}  {msg}", flush=True)


def load_env():
    env = {}
    p = ROOT / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    over = {k: v for k, v in os.environ.items() if k in env or k.startswith(("TELEGRAM_", "G2_", "ROBOT_", "RELAY_"))}
    return {**env, **over}


# ---------------- ロボット ----------------
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class RealRobot:
    """server.py の API をそのまま使う"""

    def __init__(self, url):
        self.url = url.rstrip("/")

    def _req(self, path, body=None, timeout=3):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(self.url + path, data=data, method="GET" if body is None else "POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with _opener.open(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                return json.loads(e.read().decode("utf-8"))
            except ValueError:
                return {"ok": False, "error": f"HTTP {e.code}"}

    def status(self):
        try:
            return self._req("/api/robot/status", timeout=2)
        except Exception:
            return None

    def run(self, task):
        if task == "dance":
            res = self._req("/api/robot/dance", {})
            if res.get("ok"):
                threading.Thread(target=self._go_when_ready, daemon=True).start()
            return res
        return self._req("/api/robot/run", {"id": task})

    def _go_when_ready(self):
        for _ in range(120):
            st = self.status() or {}
            if st.get("state") == "ready":
                self._req("/api/robot/go", {"t": 0})
                return
            if st.get("state") in ("error", "done", "frozen"):
                return
            time.sleep(0.5)

    def stop(self):
        return self._req("/api/robot/stop", {})

    def estop(self):
        return self._req("/api/robot/estop", {})


class MockRobot:
    """ロボットなしで試す用。server.py の status と同じ形を返す"""

    SECONDS = 20

    def __init__(self):
        self.lock = threading.Lock()
        self.state, self.label, self.log, self.t0, self.rc = "idle", "", [], 0.0, None
        self.boot = f"{time.time():.0f}"
        self.fail_at = 8  # 最初の 1 回だけ、8 秒目で USB が抜けたことにする（台本）

    def status(self):
        with self.lock:
            if self.state == "running" and self.fail_at and time.time() - self.t0 >= self.fail_at:
                self._fail_locked("ConnectionError: Could not connect on port COM4")
            if self.state == "running" and time.time() - self.t0 >= self.SECONDS:
                self.state, self.rc = "done", 0
                self.log.append("[exit 0]")
            el = round(time.time() - self.t0, 1) if self.state == "running" else None
            return {"running": self.state == "running", "label": self.label, "state": self.state, "detail": "",
                    "returncode": self.rc, "mock": True, "log": self.log[-15:], "elapsed": el,
                    "seconds": self.SECONDS, "boot": self.boot}

    def run(self, task):
        with self.lock:
            if self.state == "running":
                return {"ok": False, "msg": f"{self.label} is running"}
            self.state, self.label, self.t0, self.rc = "running", task or "pick", time.time(), None
            self.log = ["SOFollower connected", "STATE running"]
        return {"ok": True}

    def fail(self):
        with self.lock:
            if self.state != "running":
                return False
            self._fail_locked("ConnectionError: Could not connect on port COM4")
        return True

    def _fail_locked(self, line):
        self.fail_at = None
        self.state, self.rc = "error", 1
        self.log += [line, "[exit 1]"]

    def stop(self):
        with self.lock:
            if self.state == "running":
                self.state, self.rc = "done", 0
                self.log.append("[exit 0]")
        return {"ok": True}

    def estop(self):
        with self.lock:
            if self.state == "running":
                self.state = "frozen"
        return {"ok": True}


def execute(robot, cmd):
    """中継から来た命令を 1 つ実行して、結果を返す"""
    op, task = cmd.get("op"), cmd.get("task") or "pick"
    log(f"命令: {op} {task if op in ('run', 'mock_run') else ''}")
    try:
        if op == "run":
            res = robot.run(task)
        elif op == "stop":
            res = robot.stop()
        elif op == "estop":
            res = robot.estop()
        elif op == "mock_fail" and isinstance(robot, MockRobot):
            res = {"ok": robot.fail(), "msg": "the robot is not running"}
        elif op == "mock_run" and isinstance(robot, MockRobot):
            res = robot.run(task)
        else:
            return None   # 本物のロボットは mock_ の命令を無視する
        ok = bool(res.get("ok"))
        return {"id": cmd.get("id"), "op": op, "ok": ok, "msg": None if ok else (res.get("msg") or res.get("error"))}
    except Exception as e:
        return {"id": cmd.get("id"), "op": op, "ok": False, "msg": str(e)}


# ---------------- Telegram（PC だけで動かすとき） ----------------
class Telegram:
    def __init__(self, token, chat_id):
        self.base = f"https://api.telegram.org/bot{token}/"
        self.chat_id = chat_id

    def call(self, method, http_timeout=10, **params):
        req = urllib.request.Request(self.base + method, data=json.dumps(params).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=http_timeout) as r:
                return json.loads(r.read().decode("utf-8")).get("result")
        except urllib.error.HTTPError as e:
            log(f"Telegram {method} エラー: {e.code} {e.read().decode('utf-8', 'replace')[:200]}")
        except Exception as e:
            log(f"Telegram {method} に送れません: {e}")
        return None

    def run_effects(self, fx, on_msg_id):
        for f in fx:
            if f["type"] == "answer":
                self.call("answerCallbackQuery", callback_query_id=f["id"], text=f["text"], show_alert=f["alert"])
                continue
            if not self.chat_id:
                log(f"（chat_id が未設定なので送らない）{f['text'][:60]}")
                continue
            params = {"chat_id": self.chat_id, "text": f["text"], "parse_mode": "HTML",
                      "disable_web_page_preview": True}
            if f.get("buttons"):
                params["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in f["buttons"]]]}
            if f.get("reply_to"):
                params["reply_parameters"] = {"message_id": f["reply_to"], "allow_sending_without_reply": True}
            msg = self.call("sendMessage", **params)
            if msg and f.get("card_id"):
                on_msg_id(f["card_id"], msg.get("message_id"))


class LocalHub:
    """状態をメモリに持ち、core の関数を呼ぶ。命令はその場で実行する"""

    def __init__(self, robot, tg: Telegram, cfg: core.Config):
        self.robot, self.tg, self.cfg = robot, tg, cfg
        self.S = core.new_state()
        self.lock = threading.Lock()

    def _apply(self, fn):
        with self.lock:
            out = fn(self.S)
            cmds = core.take_commands(self.S)
        fx = out[-1] if isinstance(out, tuple) else out
        results = [r for r in (execute(self.robot, c) for c in cmds) if r]
        with self.lock:
            fx = list(fx) + core.on_command_results(self.S, results)
        self.tg.run_effects(fx, self._remember)
        return out

    def _remember(self, card_id, msg_id):
        with self.lock:
            core.remember_msg_id(self.S, card_id, msg_id)

    def poll(self):
        st = self.robot.status()
        prev = self.S["prev_state"]
        self._apply(lambda S: core.on_robot_status(S, self.cfg, st))
        if st and st.get("state") != prev:
            log(f"ロボット: {prev} → {st.get('state')}")

    def feed(self):
        with self.lock:
            return core.feed(self.S)

    def act(self, card_id, action):
        ok, err, _ = self._apply(lambda S: core.act(S, self.cfg, card_id, action, self.cfg.operator, "G2"))
        return ok, err

    def on_update(self, u):
        self._apply(lambda S: core.on_telegram(S, self.cfg, u, self.tg.chat_id))


def run_local(robot, env, cfg, port):
    token = env.get("TELEGRAM_BOT_TOKEN")
    if not token:
        sys.exit(".env に TELEGRAM_BOT_TOKEN がありません（.env.example を見てください）")
    g2_token = env.get("G2_TOKEN")
    if not g2_token:
        sys.exit(f".env に G2_TOKEN がありません。例えばこれを書いてください:\nG2_TOKEN={secrets.token_urlsafe(30)}")
    tg = Telegram(token, env.get("TELEGRAM_CHAT_ID"))
    hook = (tg.call("getWebhookInfo") or {}).get("url")
    if hook:
        sys.exit("このボットは Lambda の中継につながっています（webhook あり）。--relay で起動してください。\n"
                 "どうしても PC だけで動かすなら、relay/deploy.py --unhook で webhook を外してから。")
    hub = LocalHub(robot, tg, cfg)

    def robot_loop():
        while True:
            try:
                hub.poll()
            except Exception as e:
                log(f"ロボットを見るところでエラー: {e}")
            time.sleep(POLL)

    def telegram_loop():
        old = tg.call("getUpdates", offset=-1, timeout=0) or []
        offset = old[-1]["update_id"] + 1 if old else None
        while True:
            params = {"timeout": 25, "allowed_updates": ["message", "callback_query"]}
            if offset:
                params["offset"] = offset
            updates = tg.call("getUpdates", http_timeout=35, **params)
            if updates is None:
                time.sleep(3)
                continue
            for u in updates:
                offset = u["update_id"] + 1
                try:
                    hub.on_update(u)
                except Exception as e:
                    log(f"Telegram の処理でエラー: {e}")

    threading.Thread(target=robot_loop, daemon=True).start()
    threading.Thread(target=telegram_loop, daemon=True).start()
    srv = ThreadingHTTPServer(("0.0.0.0", port), make_handler(hub, g2_token))
    log(f"PC だけで動かします。G2 用の口: http://<PC の IP>:{port}  （Ctrl+C で終了）")
    srv.serve_forever()


def make_handler(hub: LocalHub, token: str):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            pass

        def _send(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._cors()
            self.end_headers()
            self.wfile.write(body)

        def _cors(self):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

        def _authed(self):
            got = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
            return secrets.compare_digest(got, token)

        def do_OPTIONS(self):
            self.send_response(204)
            self._cors()
            self.end_headers()

        def do_GET(self):
            if self.path.split("?")[0] != "/g2/feed":
                return self._send(404, {"error": "not found"})
            return self._send(200, hub.feed()) if self._authed() else self._send(401, {"error": "bad token"})

        def do_POST(self):
            if self.path.split("?")[0] != "/g2/act":
                return self._send(404, {"error": "not found"})
            if not self._authed():
                return self._send(401, {"error": "bad token"})
            try:
                n = min(int(self.headers.get("Content-Length") or 0), 4096)
                body = json.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                return self._send(400, {"error": "bad json"})
            ok, err = hub.act(body.get("cardId"), str(body.get("actionId", "")))
            return self._send(200 if ok else 409, {"ok": ok, "error": err})

    return Handler


# ---------------- Lambda の中継につなぐとき ----------------
def run_relay(robot, env):
    url = (env.get("RELAY_URL") or "").rstrip("/")
    rtoken = env.get("ROBOT_TOKEN")
    if not url or not rtoken:
        sys.exit(".env に RELAY_URL と ROBOT_TOKEN がありません（relay/deploy.py が出した値を書く）")
    log(f"中継につなぎます: {url}  （Ctrl+C で終了）")
    results, prev, fails = [], None, 0
    while True:
        t0 = time.time()
        st = robot.status()
        if st and st.get("state") != prev:
            log(f"ロボット: {prev} → {st.get('state')}")
            prev = st.get("state")
        try:
            req = urllib.request.Request(url + "/robot/sync", data=json.dumps({"status": st, "results": results}).encode(),
                                         headers={"Content-Type": "application/json", "Authorization": f"Bearer {rtoken}"})
            with urllib.request.urlopen(req, timeout=10) as r:
                cmds = json.loads(r.read().decode("utf-8")).get("commands") or []
            results = []
            if fails:
                log("中継にまたつながりました")
            fails = 0
            for c in cmds:
                res = execute(robot, c)
                if res:
                    results.append(res)
        except Exception as e:
            fails += 1
            if fails in (1, 10) or fails % 60 == 0:
                log(f"中継につながりません（{fails} 回目）: {e}")
        time.sleep(max(0.2, POLL - (time.time() - t0)))


def find_chat(token):
    tg = Telegram(token, None)
    if (tg.call("getWebhookInfo") or {}).get("url"):
        print("Lambda の中継につながっている間は調べられません（webhook あり）。")
        return
    ups = tg.call("getUpdates", timeout=0) or []
    seen, users = {}, {}
    for u in ups:
        m = u.get("message") or u.get("my_chat_member") or {}
        c = m.get("chat")
        if c:
            seen[c["id"]] = f"{c.get('type')}: {c.get('title') or c.get('username') or c.get('first_name')}"
        f = m.get("from")
        if f and not f.get("is_bot"):
            users[f["id"]] = f.get("first_name") or f.get("username") or "?"
    if not seen:
        print("見つかりません。グループでボットに何か送ってから（例: /status）、もう一度実行してください。")
    print("chat_id（グループの番号）:")
    for cid, desc in seen.items():
        print(f"  {cid}\t{desc}")
    print("送った人の user ID（TELEGRAM_ALLOWED_USER_IDS 用）:")
    for uid, name in users.items():
        print(f"  {uid}\t{name}")


def main():
    ap = argparse.ArgumentParser(description="SO-101 と Telegram と G2 の橋渡し")
    ap.add_argument("--relay", action="store_true", help="Lambda の中継につなぐ（RELAY_URL・ROBOT_TOKEN を使う）")
    ap.add_argument("--mock", action="store_true", help="ロボットなしで動いたふりをする")
    ap.add_argument("--find-chat", action="store_true", help="ボットが見たグループの chat_id を出す")
    ap.add_argument("--port", type=int, default=8787, help="PC だけで動かすときの G2 用の口")
    args = ap.parse_args()

    env = load_env()
    if args.find_chat:
        if not env.get("TELEGRAM_BOT_TOKEN"):
            sys.exit(".env に TELEGRAM_BOT_TOKEN がありません")
        return find_chat(env["TELEGRAM_BOT_TOKEN"])

    robot = MockRobot() if args.mock else RealRobot(env.get("ROBOT_URL", "http://127.0.0.1:8765"))
    if args.mock:
        robot.run("pick")
    try:
        if args.relay:
            run_relay(robot, env)
        else:
            run_local(robot, env, core.Config.from_env(env, mock=args.mock), args.port)
    except KeyboardInterrupt:
        log("終了します")


if __name__ == "__main__":
    main()
