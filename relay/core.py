"""ロボット・Telegram・G2 をつなぐ

状態 S は JSON にできる dict。手元（robot/bridge.py）ではメモリに、Lambda では DynamoDB に置く。
各関数は S を書き換え、「Telegram に送るもの」などの effects を返す。送るのは呼んだ側。
ロボットへの命令は S["commands"] に積み、ロボット PC 側が取りに来て実行する。
"""
from __future__ import annotations

import html
import time
from datetime import datetime, timedelta, timezone

OFFLINE_AFTER = 15  # この秒数、ロボットの様子が届かなければ「オフライン」
NOTE_SECONDS = 6    # 操作のあとの一言を G2 に出しておく秒数

# ログの最後の数行から原因の見当をつける
USB_GONE = ("Robot USB cable unplugged", "plug the robot's USB cable back in")
CAUSES = [
    ("SerialTimeoutException", *USB_GONE),
    ("Write timeout", *USB_GONE),
    ("ClearCommError", *USB_GONE),
    ("PermissionError(13", *USB_GONE),
    ("Could not connect on port", "Robot USB unplugged or COM port changed", "check the robot's USB cable"),
    ("Input voltage", "Motor voltage too low", "check the robot's power adapter and outlet"),
    ("Overload", "Motor overloaded (arm blocked or pushed)", "make sure nothing is touching the arm"),
    ("モーターが熱い", "Motors are too hot", "let the robot rest for a few minutes"),
    ("OpenCVCamera", "Front camera stopped sending frames", "check the front camera's USB cable"),
    ("status packet", "Lost communication with the motors", "check the robot's USB cable and power"),
]

ROBOT_ACTIONS = {"stop", "estop"}
CARD_ACTIONS = {"stop", "estop", "ask_staff", "thanks", "onmyway", "dismiss"}
RUNNING_STATES = ("starting", "connecting", "moving_to_start", "ready", "dancing", "running")


def new_state():
    return {
        "status": None, "last_ok": 0.0, "last_sync": 0.0, "offline_alerted": None, "prev_state": None,
        "last_task": "pick", "runs_today": 0, "alerts_today": 0, "day": "",
        "card": None, "card_msg_id": None, "last_alert": None, "note": None, "note_until": 0.0,
        "commands": [], "cmd_seq": 0,
    }


class Config:
    def __init__(self, operator="Operator", allowed=(), tz_minutes=540, mock=False):
        self.operator = operator
        self.allowed = set(allowed)
        self.tz = timezone(timedelta(minutes=tz_minutes))
        self.mock = mock

    @classmethod
    def from_env(cls, env, mock=False):
        allowed = [int(x) for x in env.get("TELEGRAM_ALLOWED_USER_IDS", "").replace(" ", "").split(",") if x]
        return cls(env.get("G2_OPERATOR_NAME", "Operator"), allowed, int(env.get("TZ_OFFSET_MINUTES", "540")), mock)

    def now(self):
        return datetime.now(self.tz)

    def hhmm(self):
        return self.now().strftime("%H:%M")


def send(text, buttons=None, reply_to=None, card_id=None):
    """Telegram に送る。card_id があれば、送れたメッセージ番号をそのカードに覚えさせる"""
    return {"type": "send", "text": text, "buttons": buttons, "reply_to": reply_to, "card_id": card_id}


def answer(callback_id, text, alert=False):
    return {"type": "answer", "id": callback_id, "text": text, "alert": alert}


def known_cause(lines):
    """一覧にある原因なら (原因, やること)、なければ None"""
    tail = [l for l in lines if not l.startswith("[")][-8:]
    text = "\n".join(tail)
    for pat, cause, todo in CAUSES:
        if pat in text:
            return cause, todo
    return None


def guess(lines):
    return known_cause(lines) or ("Unknown error (log is in Telegram)",
                                  "check around the robot, its USB cable and power")


def self_stop(lines):
    """ロボットが自分で止めて戻ったとき（モーターが熱いなど）の原因。人が止めたときは None"""
    if not any("止めた: " in l for l in lines):
        return None
    return known_cause(lines)


# ---------------- ロボットの様子が届いたとき ----------------
def on_robot_status(S, cfg: Config, st, now=None):
    """st: server.py の /api/robot/status の中身。server.py に届かなかったときは None"""
    now = now or time.time()
    fx = []
    today = cfg.now().strftime("%Y-%m-%d")
    if S["day"] != today:
        S["day"], S["runs_today"], S["alerts_today"] = today, 0, 0
    S["last_sync"] = now
    if st is None:
        fx += check_offline(S, cfg, now)
        return fx
    if S["offline_alerted"]:
        S["offline_alerted"] = None
        _note(S, "Robot is back online", now)
        fx.append(send("✅ Robot is back online."))
    S["status"], S["last_ok"] = st, now
    state = st.get("state")
    if st.get("label"):
        S["last_task"] = st["label"]
    prev, S["prev_state"] = S["prev_state"], state
    if prev is None or prev == state:
        return fx
    if state in ("done", "error") and prev not in ("done", "error", "idle"):
        S["runs_today"] += 1
    label = st.get("label") or "task"
    if state in RUNNING_STATES and prev not in RUNNING_STATES and S["card"] and S["card"]["kind"] == "alert":
        # トラブルのあと、現地の人が動かし直した
        reply_to = S["card_msg_id"]
        S["card"] = None
        _note(S, f"Restarted on site: {label}", now)
        fx.append(send(f"▶️ SO-101 restarted on site: <b>{html.escape(label)}</b>", reply_to=reply_to))
    if state == "error":
        cause, todo = guess(st.get("log") or [])
        fx += _alert(S, cfg, f"SO-101 stopped ({label})", cause, todo, task=st.get("label"),
                     log_tail=st.get("log") or [])
    elif state == "frozen":
        fx.append(send("🛑 SO-101 emergency stop: the arm is frozen in place."))
    elif state == "done" and prev in ("running", "dancing", "returning", "starting") and self_stop(st.get("log") or []):
        # 正常に終わった形だが、途中でロボットが自分で止めていた
        cause, todo = self_stop(st.get("log") or [])
        fx += _alert(S, cfg, f"SO-101 stopped itself ({label})", cause, todo, task=st.get("label"),
                     log_tail=st.get("log") or [])
    elif state == "done" and prev in ("running", "dancing", "returning", "starting"):
        _note(S, f"{label} finished OK", now)
        if S["card"] and S["card"]["kind"] == "alert":
            S["card"] = None
        fx.append(send(f"✅ SO-101 finished <b>{html.escape(label)}</b> OK."))
    return fx


def check_offline(S, cfg: Config, now=None):
    """ロボット（server.py）やロボット PC から様子が来なくなったら 1 回だけ知らせる"""
    now = now or time.time()
    if not S["last_ok"] or now - S["last_ok"] <= OFFLINE_AFTER or S["offline_alerted"]:
        return []
    if now - S["last_sync"] > OFFLINE_AFTER:
        S["offline_alerted"] = "pc"
        return _alert(S, cfg, "Robot PC is offline", "the robot PC lost power, network, or bridge.py stopped",
                      "check the robot PC and its network", task=None)
    S["offline_alerted"] = "app"
    return _alert(S, cfg, "Robot app is not responding", "server.py stopped, or the PC went to sleep",
                  "check the robot PC's screen and restart server.py", task=None)


def _alert(S, cfg, title, cause, todo, task, log_tail=()):
    S["alerts_today"] += 1
    cid = f"a{int(time.time() * 1000)}"
    S["last_alert"] = {"title": title, "cause": cause, "todo": todo, "time": cfg.hhmm(), "task": task}
    acts = [("ask_staff", "Ask staff to restart" if task else "Ask venue staff"), ("dismiss", "Dismiss")]
    S["card"] = {"id": cid, "kind": "alert", "time": cfg.hhmm(), "title": title,
                 "body": f"Likely cause: {cause}", "actions": [{"id": a, "label": l} for a, l in acts]}
    S["card_msg_id"] = None
    tail = "\n".join(l for l in log_tail if not l.startswith("["))[-400:]
    text = (f"⚠️ <b>{html.escape(title)}</b> at {cfg.hhmm()}\n"
            f"Likely cause: {html.escape(cause)}\nWhat to do: {html.escape(todo)}")
    if task:
        text += f"\nThen restart <b>{html.escape(task)}</b> on the robot PC."
    if tail:
        text += f"\n\n<pre>{html.escape(tail)}</pre>"
    buttons = [("👍 I'm on it", f"{cid}:onit")]
    return [send(text, buttons, card_id=cid)]


def _note(S, text, now=None):
    S["note"], S["note_until"] = text, (now or time.time()) + NOTE_SECONDS


def remember_msg_id(S, card_id, msg_id):
    if S["card"] and S["card"]["id"] == card_id:
        S["card_msg_id"] = msg_id


# ---------------- G2 に渡す ----------------
def feed(S, now=None):
    now = now or time.time()
    st = S["status"] or {}
    online = now - S["last_ok"] < OFFLINE_AFTER
    state = st.get("state", "offline") if online else "offline"
    state = {"connecting": "starting", "moving_to_start": "starting", "ready": "starting",
             "dancing": "running", "returning": "running"}.get(state, state)
    return {
        "robot": {
            "name": "SO-101", "state": state,
            "task": st.get("label") or None,
            "elapsed": int(st["elapsed"]) if st.get("elapsed") is not None else None,
            "seconds": int(st["seconds"]) if st.get("seconds") else None,
            "runsToday": S["runs_today"], "alertsToday": S["alerts_today"],
        },
        "card": S["card"],
        "note": S["note"] if now < S["note_until"] else None,
    }


# ---------------- 操作（G2 からも Telegram からもここに来る） ----------------
def act(S, cfg: Config, card_id, action, who, via, now=None):
    """戻り値: (ok, error, effects)"""
    now = now or time.time()
    if action not in CARD_ACTIONS:
        return False, "unknown action", []
    if card_id and (not S["card"] or S["card"]["id"] != card_id):
        return False, "that card is gone", []
    reply_to = S["card_msg_id"] if S["card"] else None
    S["card"] = None
    by = f"{html.escape(who)} (via {via})"
    if action in ROBOT_ACTIONS:
        if now - S["last_sync"] > OFFLINE_AFTER:
            _note(S, "Robot PC is offline", now)
            return False, "robot PC is offline", []
        _command(S, action)
        if action == "stop":
            _note(S, "Stopping (arm returns to rest)", now)
            return True, None, [send(f"⏹ {by}: stop", reply_to=reply_to)]
        _note(S, "E-STOP sent", now)
        return True, None, [send(f"🛑 {by}: EMERGENCY STOP", reply_to=reply_to)]
    if action == "ask_staff":
        a = S["last_alert"] or {"title": "SO-101 needs a check", "todo": "check the robot"}
        then = f", then restart {html.escape(a['task'])} on the robot PC" if a.get("task") else ""
        _note(S, "Asked venue staff on Telegram", now)
        return True, None, [send(f"🙋 <b>Venue staff, could you help?</b>\n{html.escape(a['title'])}: "
                                 f"please {html.escape(a['todo'])}{then}.\n— {by}", reply_to=reply_to)]
    if action == "thanks":
        _note(S, 'Sent "Thanks!" to the group', now)
        return True, None, [send(f"🙏 Thanks! — {by}", reply_to=reply_to)]
    if action == "onmyway":
        _note(S, 'Sent "On my way" to the group', now)
        return True, None, [send(f"🏃 On my way. — {by}", reply_to=reply_to)]
    return True, None, []  # dismiss


def _command(S, op, task=None):
    S["cmd_seq"] += 1
    S["commands"].append({"id": S["cmd_seq"], "op": op, "task": task})
    S["commands"] = S["commands"][-10:]


def take_commands(S):
    """ロボット PC が取りに来たときに渡す（渡したら消す）"""
    cmds, S["commands"] = S["commands"], []
    return cmds


def on_command_results(S, results, now=None):
    """ロボット PC が命令を実行した結果。失敗だけ知らせる"""
    fx = []
    for r in results or []:
        if not r.get("ok"):
            msg = str(r.get("msg") or "failed")[:120]
            _note(S, f"Could not {r.get('op')}: {msg}", now)
            fx.append(send(f"⚠️ Could not {html.escape(str(r.get('op')))}: {html.escape(msg)}"))
    return fx


# ---------------- Telegram から届いたもの ----------------
def on_telegram(S, cfg: Config, u, chat_id, now=None):
    now = now or time.time()
    fx = []
    if "callback_query" in u:
        q = u["callback_query"]
        user = q.get("from", {})
        name = user.get("first_name") or user.get("username") or "someone"
        cid, _, action = (q.get("data") or "").partition(":")
        if action == "onit":
            fx.append(answer(q["id"], "Thanks!"))
            fx.append(send(f"👍 {html.escape(name)} is on it.", reply_to=q.get("message", {}).get("message_id")))
            _message_card(S, cfg, name, "I'm on it.")
            return fx
        if cfg.allowed and user.get("id") not in cfg.allowed:
            return [answer(q["id"], "You are not allowed to control the robot.", alert=True)]
        ok, err, more = act(S, cfg, cid if S["card"] else None, action, name, "Telegram", now)
        return [answer(q["id"], "Done" if ok else (err or "Failed"))] + more
    m = u.get("message")
    if not m or str(m.get("chat", {}).get("id")) != str(chat_id):
        return fx
    text = (m.get("text") or "").strip()
    sender = m.get("from", {})
    if not text or sender.get("is_bot"):
        return fx
    name = sender.get("first_name") or sender.get("username") or "someone"
    cmd = text.split()[0].split("@")[0].lower()
    if cmd == "/status":
        f = feed(S, now)["robot"]
        return [send(f"SO-101: <b>{f['state']}</b> {html.escape(f['task'] or '')}\n"
                     f"Today: {f['runsToday']} runs, {f['alertsToday']} alerts")]
    if cmd == "/fail":   # モックのロボットだけが従う（デモ用）
        _command(S, "mock_fail")
        return fx
    if cmd == "/run":    # モックのロボットだけが従う（デモ用）
        _command(S, "mock_run", S["last_task"])
        return fx
    if text.startswith("/"):
        return fx
    _message_card(S, cfg, name, text)
    return fx


def _message_card(S, cfg, name, text):
    # グループの人の発言を G2 に出す
    if S["card"] and S["card"]["kind"] == "alert":
        return
    acts = [("thanks", "Thanks!"), ("onmyway", "On my way"), ("dismiss", "Dismiss")]
    S["card"] = {"id": f"m{int(time.time() * 1000)}", "kind": "message", "time": cfg.hhmm(), "title": name,
                 "body": text[:120], "actions": [{"id": a, "label": l} for a, l in acts]}
    S["card_msg_id"] = None
