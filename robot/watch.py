"""SO-101 の見守り（会場の PC で、server.py とは別の窓で動かす）

展示本体（server.py・画面）には何も書き込まない。読むだけ。

  - server.py の /api/robot/status を 5 秒ごとに見る
  - app/data/logs に新しくできたロボットのログを読み、エラーで終わっていたら原因の見当をつけて SNS でメールする
    特に「袋に入れて」でロボットが起動しなかったときは、スタッフ不在モード（Ctrl+6）だと画面が
    「ロボットが起動しません」のまま止まって次の人が遊べないので、会場の人に頼むことも書いて送る
  - server.py が 1 分以上応答しなければメールする（戻ったらもう一度）
  - 1 分ごとに CloudWatch へ「見守りは動いています」（SO101 / Heartbeat）を送る
    → 来なくなったら CloudWatch のアラームが SNS でメールする（PC・ネット・この見守りのどれが止まっても気づける）
  - ロボットが止まっている間だけ、内蔵カメラと画面を撮り、状態と一緒に 1 枚の HTML にして S3 に上げる
    （ロボットが動いている間は撮らない。lerobot が 1 秒に 30 回を保てないと AI が失敗しやすくなるため）
    スマホでは、起動したときにメールで届くリンク（期限つき）で見る。S3 は公開しない

起動:   python monitor\\watch.py      （server.py を起動してから。C:\\lerobot の python ではなく、ふだんの python で）
止める: この窓で Ctrl+C（閉場後にアラームのメールが来ないよう、アラームの通知を止めてから終わる）
設定:   monitor\\monitor.json
"""
from __future__ import annotations

import base64
import csv
import json
import os
import sys
import time
import urllib.request
from collections import deque
from datetime import datetime
from html import escape
from pathlib import Path

os.environ.setdefault("OPENCV_VIDEOIO_MSMF_ENABLE_HW_TRANSFORMS", "0")  # lerobot と同じ（カメラを開くのが速くなる）

try:
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ProfileNotFound
except ImportError:
    sys.exit("boto3 がありません。C:\\lerobot の python ではなく、ふだんの python で起動してください。")

HERE = Path(__file__).resolve().parent
APP = HERE.parent / "app"
LOGS = APP / "data" / "logs"
RECORDS = APP / "data" / "records.csv"

POLL = 5            # server.py を見る間隔（秒）
HEARTBEAT = 30      # CloudWatch に「動いています」を送る間隔（アラームは 1 分ごとに見るので、その半分）
PAGE = 30           # スマホ用のページを上げ直す間隔
SERVER_DOWN = 60    # server.py がこの秒数 応答しなければメール
SAME_GAP = 180      # 同じ種類のメールは、この秒数あける
PAGE_KEY = "live/index.html"

LABEL_JA = {"pick": "袋に入れて", "dance": "踊って", "teleop": "自分で動かしてみる"}
STATE_JA = {
    "idle": "待機中", "starting": "起動中", "running": "動いている", "done": "待機中（前回は正常に終了）",
    "error": "待機中（前回はエラーで終了）", "frozen": "非常停止", "connecting": "接続中",
    "moving_to_start": "準備中", "ready": "準備できた", "dancing": "踊っている", "returning": "戻っている",
}

# ログの最後の数行から原因の見当をつける（11/20・11/21 のログに実際に出たもの）。上から順に見る
CAUSES = [
    ("Could not connect on port", "ロボットの USB が抜けた / COM 番号が変わった",
     "ロボットの USB ケーブルが抜けていないか見てもらう"),
    ("Input voltage", "モーターの電圧が足りない",
     "ロボットの電源アダプタとコンセントを見てもらう"),
    ("Overload", "モーターに無理な力がかかった（腕が何かに引っかかった・押さえられた）",
     "腕のまわりに物や手がないか見てもらう"),
    ("モーターが熱い", "モーターが熱くなっている",
     "しばらく休ませる（「踊って」を選ばないでもらう）"),
    ("OpenCVCamera", "ロボットの前のカメラの映像が取れない・遅れた",
     "前のカメラの USB を見てもらう"),
    ("status packet", "ロボットとの通信エラー",
     "ロボットの USB ケーブルと電源を見てもらう"),
]


def log(msg):
    print(f"{datetime.now():%H:%M:%S}  {msg}", flush=True)


def load_conf():
    conf = json.loads((HERE / "monitor.json").read_text(encoding="utf-8"))
    missing = [k for k in ("topic_arn", "bucket") if not conf.get(k)]
    if missing:
        sys.exit(f"monitor.json の {', '.join(missing)} が空です。AWS で作ったものを書いてください。")
    return conf


# ---------------- AWS ----------------
class Cloud:
    def __init__(self, conf):
        self.conf = conf
        try:
            sess = boto3.Session(profile_name=conf["profile"], region_name=conf["region"])
        except ProfileNotFound:
            sys.exit(f"AWS のプロファイル「{conf['profile']}」がありません。"
                     f"aws configure --profile {conf['profile']} で、会場 PC 用の IAM ユーザーのキーを登録してください。")
        cfg = Config(connect_timeout=5, read_timeout=20, retries={"max_attempts": 2})
        self.sns = sess.client("sns", config=cfg)
        self.cw = sess.client("cloudwatch", config=cfg)
        # 期限つきリンクは東京リージョンの入口で作る（作ったばかりのバケットでも転送されずに開けるように）
        region = conf["region"]
        self.s3 = sess.client("s3", endpoint_url=f"https://s3.{region}.amazonaws.com",
                              config=cfg.merge(Config(signature_version="s3v4", s3={"addressing_style": "virtual"})))
        self.hours = float(conf.get("link_hours", 14))
        self.url = self.s3.generate_presigned_url(
            "get_object", Params={"Bucket": conf["bucket"], "Key": PAGE_KEY}, ExpiresIn=int(self.hours * 3600))
        self.last_sent = {}

    def notify(self, subject, body, kind=None):
        now = time.time()
        if kind and now - self.last_sent.get(kind, 0) < SAME_GAP:
            log(f"（同じ種類のメールを送ったばかりなので省略）{subject}")
            return
        if kind:
            self.last_sent[kind] = now
        log(f"メール: {subject}")
        msg = f"{body}\n\n様子（スマホで開く）:\n{self.url}"
        try:
            self.sns.publish(TopicArn=self.conf["topic_arn"], Subject=subject[:99], Message=msg)
        except Exception as e:
            # 件名に日本語が使えないと言われたら、件名は英語にして、日本語の件名は本文の先頭に入れて送り直す
            if "InvalidParameter" in str(e):
                try:
                    self.sns.publish(TopicArn=self.conf["topic_arn"], Subject="SO-101 alert", Message=f"{subject}\n\n{msg}")
                    return
                except Exception as e2:
                    e = e2
            log(f"  メールを送れませんでした: {e}")

    def heartbeat(self):
        try:
            self.cw.put_metric_data(Namespace="SO101",
                                    MetricData=[{"MetricName": "Heartbeat", "Value": 1, "Unit": "Count"}])
        except Exception as e:
            log(f"CloudWatch に送れませんでした: {e}")

    def alarm(self, on):
        """アラームの通知を入れる / 止める（閉場後に「止まった」メールが来ないように）"""
        name = self.conf.get("alarm_name")
        if not name:
            return
        try:
            (self.cw.enable_alarm_actions if on else self.cw.disable_alarm_actions)(AlarmNames=[name])
            log(f"アラーム {name} の通知を{'入れました' if on else '止めました'}")
        except Exception as e:
            log(f"アラームの通知を切り替えられませんでした: {e}")

    def upload(self, html):
        try:
            self.s3.put_object(Bucket=self.conf["bucket"], Key=PAGE_KEY, Body=html.encode("utf-8"),
                               ContentType="text/html; charset=utf-8", CacheControl="no-store")
            return True
        except Exception as e:
            log(f"ページを上げられませんでした: {e}")
            return False


# ---------------- 会場 PC の中を見る ----------------
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # localhost にプロキシを通さない


def fetch_status(server):
    try:
        with _opener.open(server + "/api/robot/status", timeout=2) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def read_records():
    """records.csv の全行数と、今日の分（同じ時刻の重複は1つに）"""
    today = datetime.now().strftime("%Y-%m-%d")
    total, rows = 0, {}
    try:
        with open(RECORDS, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                total += 1
                t = r.get("時刻") or ""
                if t.startswith(today):
                    rows[t] = r
    except OSError:
        pass
    return total, list(rows.values())


_cam_failed = False   # 「カメラを開けない」を窓に出すのは、続いている間は1回だけ


def capture_camera(index):
    """内蔵カメラを開いて1枚撮って閉じる（開きっぱなしにしない）"""
    global _cam_failed
    try:
        import cv2
        cap = cv2.VideoCapture(index, cv2.CAP_ANY)   # lerobot と同じ開き方（番号の振り方をそろえる）
        try:
            if not cap.isOpened():
                if not _cam_failed:
                    log(f"カメラ {index} 番を開けません（Windows のカメラのプライバシー設定・番号を確かめる）")
                _cam_failed = True
                return None
            _cam_failed = False
            cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
            frame = None
            for _ in range(8):   # 開いた直後は暗いので何枚か捨てる
                ok, f = cap.read()
                if ok:
                    frame = f
            if frame is None:
                return None
            h, w = frame.shape[:2]
            if w > 480:
                frame = cv2.resize(frame, (480, int(h * 480 / w)))
            ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
            return buf.tobytes() if ok else None
        finally:
            cap.release()
    except Exception as e:
        log(f"カメラで撮れませんでした: {e}")
        return None


def capture_screen():
    try:
        import io
        from PIL import ImageGrab
        img = ImageGrab.grab(all_screens=True).convert("RGB")
        if img.width > 960:
            img = img.resize((960, int(img.height * 960 / img.width)))
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=60)
        return buf.getvalue()
    except Exception as e:
        log(f"画面を撮れませんでした: {e}")
        return None


def exit_code(lines):
    for line in reversed(lines):
        if line.startswith("[exit "):
            try:
                return int(line[6:].rstrip("]"))
            except ValueError:
                return -1
    return None


def guess(lines):
    tail = [l for l in lines if not l.startswith("[")][-6:]
    text = "\n".join(tail)
    for pat, cause, todo in CAUSES:
        if pat in text:
            return cause, todo
    last = tail[-1].strip() if tail else ""
    return (f"不明（{last[:80]}）" if last else "不明（ロボットにつながらなかった）",
            "ロボットのまわりと、USB・電源を見てもらう")


# ---------------- 見守り本体 ----------------
class Monitor:
    def __init__(self, conf, cloud: Cloud):
        self.conf, self.cloud = conf, cloud
        self.started = time.time()
        self.status = None
        self.last_ok = time.time()
        self.down_notified = False
        self.boot = None
        self.done_logs: set[str] = set()
        self.events = deque(maxlen=8)   # (時刻, 見出し, 原因)
        self.stuck = None               # 画面が止まっているかも: {"time", "cause", "records"}
        self.cam = self.scr = None      # (jpeg, 撮った時刻)
        self.scan_logs()                # 起動前のログは知らせない

    # ---- server.py ----
    def poll(self):
        st = fetch_status(self.conf["server"])
        now = time.time()
        if st is None:
            if now - self.last_ok > SERVER_DOWN and not self.down_notified:
                self.down_notified = True
                self.events.appendleft((f"{datetime.now():%H:%M}", "server.py が応答しない", ""))
                self.cloud.notify(
                    "[SO-101] server.py が応答しません",
                    "server.py の窓が閉じた・エラーで止まった・PC がスリープした、のどれかです。\n"
                    "会場の人に: 画面が動いているか見てもらう。止まっていれば server.py を起動し直してもらう。")
            return
        if self.down_notified:
            self.down_notified = False
            self.events.appendleft((f"{datetime.now():%H:%M}", "server.py が戻った", ""))
            self.cloud.notify("[SO-101] server.py が戻りました", "server.py がまた応答しています。")
        if self.boot and st.get("boot") != self.boot and self.stuck:
            self.clear_stuck("server.py が起動し直された")
        self.boot = st.get("boot")
        self.status, self.last_ok = st, now

    # ---- ロボットのログ ----
    def scan_logs(self):
        found = []
        for p in sorted(LOGS.glob("*.log")):
            if p.name in self.done_logs:
                continue
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            lines = [l for l in text.splitlines() if l.strip()]
            rc = exit_code(lines)
            if rc is None:   # まだ動いている（ずっと終わらないものは、そのうち見るのをやめる）
                try:
                    if time.time() - p.stat().st_mtime > 900:
                        self.done_logs.add(p.name)
                except OSError:
                    pass
                continue
            self.done_logs.add(p.name)
            found.append((p, text, lines, rc))
        return found

    def check_logs(self):
        for p, text, lines, rc in self.scan_logs():
            self.analyze(p, text, lines, rc)

    def analyze(self, p, text, lines, rc):
        label = p.stem.split("_", 2)[-1]
        name = LABEL_JA.get(label, label)
        try:
            when = datetime.strptime(p.stem[:15], "%Y%m%d_%H%M%S").strftime("%H:%M")
        except ValueError:
            when = f"{datetime.now():%H:%M}"
        connected = "SOFollower connected" in text
        if rc == 0 and (label != "pick" or connected):
            if self.stuck:
                self.clear_stuck("ロボットがまた動いた")
            return
        cause, todo = guess(lines)
        tail = "\n".join(l for l in lines if not l.startswith("["))[-600:]
        if label == "pick" and not connected:
            title = "ロボットが起動しませんでした（画面が止まっています）"
            body = (f"{when}「{name}」でロボットが起動しませんでした。\n原因の見当: {cause}\n\n"
                    "スタッフ不在モードでは、画面が「ロボットが起動しません」のまま止まり、次の人が遊べません。\n"
                    f"会場の人に: {todo}。\n直ったら Ctrl+3（やり直し）、直らなければ Ctrl+9（最初に戻す）を押してもらう。")
            kind = "stuck"
            self.stuck = {"time": when, "cause": cause, "records": read_records()[0]}
        elif label == "dance":
            title = "ロボットの踊りに失敗しました（キャラだけで続けています）"
            body = (f"{when}「{name}」でロボットがエラーで止まりました。\n原因の見当: {cause}\n\n"
                    f"展示は止まっていません。続くようなら 会場の人に: {todo}。")
            kind = "dance:" + cause
        else:
            title = f"「{name}」の途中でロボットがエラーで止まりました"
            body = (f"{when}「{name}」の途中でロボットがエラーで止まりました。\n原因の見当: {cause}\n\n"
                    f"画面は次の人へ進んでいます。続くようなら 会場の人に: {todo}。")
            kind = "run:" + cause
        self.events.appendleft((when, title, cause))
        self.cloud.notify("[SO-101] " + title, f"{body}\n\nログの最後:\n{tail}", kind)

    def clear_stuck(self, why):
        log(f"「画面が止まっているかも」を解除（{why}）")
        self.events.appendleft((f"{datetime.now():%H:%M}", f"復旧: {why}", ""))
        self.stuck = None

    def check_records(self, total):
        # 誰かがキーを押して次へ進めば記録が増える → 画面はもう止まっていない
        if self.stuck and total != self.stuck["records"]:
            self.clear_stuck("体験の記録が増えた")

    # ---- スマホ用のページ ----
    def capture(self):
        st = self.status
        if st and st.get("running") and time.time() - self.last_ok < 15:
            return   # ロボットが動いている間は撮らない
        now = f"{datetime.now():%H:%M:%S}"
        idx = self.conf.get("camera_index", 0)   # null か -1 にするとカメラは使わない（画面だけ撮る）
        cam = capture_camera(int(idx)) if idx is not None and int(idx) >= 0 else None
        if cam:
            self.cam = (cam, now)
        scr = capture_screen()
        if scr:
            self.scr = (scr, now)

    def render(self, ended=False):
        st = self.status or {}
        server_ok = time.time() - self.last_ok < 15
        total, today = read_records()
        self.check_records(total)
        if ended:
            head, color = "見守りは終了しました", "#888"
        elif not server_ok:
            head, color = "server.py が応答しません", "#d33"
        elif self.stuck:
            head, color = f"{self.stuck['time']} ロボットが起動しなかった（画面が止まっているかも）", "#d33"
        elif st.get("state") == "frozen":
            head, color = "非常停止しています", "#d33"
        else:
            head, color = "正常", "#2a2"
        robot = STATE_JA.get(st.get("state", ""), st.get("state", "不明"))
        if st.get("running") and st.get("label"):
            robot += f"（{LABEL_JA.get(st['label'], st['label'])}）"
        kinds = {}
        for r in today:
            k = r.get("選んだ作業") or "選ぶ前に終了"
            kinds[k] = kinds.get(k, 0) + 1
        last = max((r["時刻"][11:16] for r in today), default="-")
        ev = "".join(f"<li><b>{escape(t)}</b> {escape(h)}" + (f"<br><small>{escape(c)}</small>" if c else "") + "</li>"
                     for t, h, c in self.events) or "<li>なし</li>"

        def img(shot, alt):
            if not shot:
                return f"<p class=dim>{alt}: まだ撮れていません</p>"
            b64 = base64.b64encode(shot[0]).decode()
            return f"<h2>{alt} <small>{shot[1]} 撮影</small></h2><img src='data:image/jpeg;base64,{b64}' alt='{alt}'>"

        return f"""<!doctype html><html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">{'' if ended else '<meta http-equiv="refresh" content="30">'}
<title>SO-101 見守り</title><style>
body{{font-family:system-ui,sans-serif;margin:0;padding:12px 16px 40px;background:#111;color:#eee;line-height:1.5}}
.st{{background:{color};color:#fff;font-weight:700;font-size:1.2em;padding:10px 12px;border-radius:8px}}
table{{border-collapse:collapse;width:100%;margin:10px 0}}td{{padding:4px 6px;border-bottom:1px solid #333;vertical-align:top}}
td:first-child{{color:#aaa;white-space:nowrap;width:7em}}h2{{font-size:1em;margin:18px 0 6px}}small,.dim{{color:#aaa}}
img{{width:100%;height:auto;border-radius:6px;display:block}}ul{{padding-left:1.2em;margin:6px 0}}#age.old{{color:#f66;font-weight:700}}
</style></head><body>
<div class="st">{escape(head)}</div>
<p>更新 {datetime.now():%H:%M:%S}（<span id="age">-</span>）</p>
<table>
<tr><td>server.py</td><td>{'応答あり' if server_ok else '応答なし'}</td></tr>
<tr><td>ロボット</td><td>{escape(robot) if server_ok else '-'}</td></tr>
<tr><td>今日の体験</td><td>{len(today)} 件（{escape('・'.join(f'{k} {v}' for k, v in kinds.items()) or 'なし')}）<br><small>最後 {last}</small></td></tr>
</table>
<h2>最近の出来事</h2><ul>{ev}</ul>
{img(self.cam, 'カメラ')}
{img(self.scr, '画面')}
<p class=dim>ロボットが動いている間は撮影を休みます。リンクの期限は見守りを起動してから {self.cloud.hours:g} 時間。</p>
<script>
const t={int(time.time() * 1000)},el=document.getElementById("age");
const tick=()=>{{const s=Math.round((Date.now()-t)/1000);el.textContent=s+" 秒前";
 el.className=s>120?"old":"";if(s>120)el.textContent+="：見守りから更新が届いていません";}};tick();setInterval(tick,1000);
</script></body></html>"""


def main():
    conf = load_conf()
    cloud = Cloud(conf)
    mon = Monitor(conf, cloud)
    mon.poll()
    if mon.status is None:
        log("server.py が応答しません。先に server.py を起動してください（このまま待ちます）")
    mon.capture()
    if not cloud.upload(mon.render()):
        sys.exit("S3 に上げられませんでした。monitor.json のバケット名・IAM の権限・ネットを確かめてください。")
    cloud.alarm(True)
    cloud.notify("[SO-101] 見守りを始めました",
                 f"見守りを始めました。下のリンクをスマホのブックマークに入れておいてください（{cloud.hours:g} 時間有効）。")
    log("様子のリンク（メールでも送りました）:\n" + cloud.url + "\n")
    log("止めるときは Ctrl+C")
    t_beat = t_page = 0.0
    try:
        while True:
            mon.poll()
            mon.check_logs()
            now = time.time()
            if now - t_beat >= HEARTBEAT:
                cloud.heartbeat()
                t_beat = now
            if now - t_page >= PAGE:
                mon.capture()
                cloud.upload(mon.render())
                t_page = now
            time.sleep(POLL)
    except KeyboardInterrupt:
        log("終了します")
        cloud.alarm(False)
        cloud.upload(mon.render(ended=True))
        cloud.notify("[SO-101] 見守りを終了しました", "見守りを止めました（止まったときのアラームも止めました）。")


if __name__ == "__main__":
    main()
