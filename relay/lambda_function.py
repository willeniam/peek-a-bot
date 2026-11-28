"""中継サーバー（AWS Lambda の関数 URL で動く）

  GET  /g2/feed       G2 アプリ: 今の様子             （Authorization: Bearer G2_TOKEN）
  POST /g2/act        G2 アプリ: 操作                 （Authorization: Bearer G2_TOKEN）
  POST /robot/sync    ロボット PC: 様子を渡し、命令を受け取る（Authorization: Bearer ROBOT_TOKEN）
  POST /telegram      Telegram の webhook             （X-Telegram-Bot-Api-Secret-Token）
  EventBridge の 1 分ごとの呼び出し: ロボット PC の見回り

状態は DynamoDB の 1 行（JSON）。書くときは版番号つきで、同時に書かれたらやり直す。
"""
from __future__ import annotations

import base64
import copy
import hmac
import json
import os
import urllib.request

import boto3
from botocore.exceptions import ClientError

import core

TABLE = boto3.resource("dynamodb").Table(os.environ["TABLE_NAME"])
ENV = os.environ
CFG = core.Config.from_env(ENV)
CHAT_ID = ENV.get("TELEGRAM_CHAT_ID", "")
TG_BASE = f"https://api.telegram.org/bot{ENV.get('TELEGRAM_BOT_TOKEN', '')}/"
KEY = {"pk": "state"}
HEARTBEAT = 5


# ---------------- 状態の読み書き ----------------
def load():
    item = TABLE.get_item(Key=KEY, ConsistentRead=True).get("Item")
    if not item:
        return core.new_state(), None
    return {**core.new_state(), **json.loads(item["data"])}, int(item["ver"])


def mutate(fn, skip=None):
    """fn(S) で S を書き換えて保存する。ほかと同時に書いたらやり直す。
    skip(前, 後) が True なら書かない"""
    for _ in range(6):
        S, ver = load()
        before = copy.deepcopy(S) if skip else None
        result = fn(S)
        if skip and ver is not None and skip(before, S):
            return result
        try:
            if ver is None:
                TABLE.put_item(Item={**KEY, "data": json.dumps(S), "ver": 1},
                               ConditionExpression="attribute_not_exists(pk)")
            else:
                TABLE.put_item(Item={**KEY, "data": json.dumps(S), "ver": ver + 1},
                               ConditionExpression="ver = :v", ExpressionAttributeValues={":v": ver})
            return result
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
    raise RuntimeError("state is busy")


def unchanged_sync(before, after):
    """時刻以外が同じで、前に書いてから HEARTBEAT 秒たっていなければ書かない"""
    times = ("last_sync", "last_ok")
    same = {k: v for k, v in before.items() if k not in times} == {k: v for k, v in after.items() if k not in times}
    return same and after["last_sync"] - before["last_sync"] < HEARTBEAT


# ---------------- Telegram ----------------
def tg(method, **params):
    req = urllib.request.Request(TG_BASE + method, data=json.dumps(params).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.loads(r.read().decode("utf-8")).get("result")
    except Exception as e:
        print(f"telegram {method} failed: {e}")
        return None


def run_effects(fx):
    for f in fx:
        if f["type"] == "answer":
            tg("answerCallbackQuery", callback_query_id=f["id"], text=f["text"], show_alert=f["alert"])
            continue
        if not CHAT_ID:
            continue
        params = {"chat_id": CHAT_ID, "text": f["text"], "parse_mode": "HTML", "disable_web_page_preview": True}
        if f.get("buttons"):
            params["reply_markup"] = {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in f["buttons"]]]}
        if f.get("reply_to"):
            params["reply_parameters"] = {"message_id": f["reply_to"], "allow_sending_without_reply": True}
        msg = tg("sendMessage", **params)
        if msg and f.get("card_id"):
            mutate(lambda S, cid=f["card_id"], mid=msg.get("message_id"): core.remember_msg_id(S, cid, mid))


# ---------------- 入口 ----------------
def respond(code, obj):
    return {"statusCode": code, "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
            "body": json.dumps(obj, ensure_ascii=False)}


def bearer_ok(headers, name):
    want = ENV.get(name, "")
    got = (headers.get("authorization") or "").removeprefix("Bearer ").strip()
    return bool(want) and hmac.compare_digest(got, want)


def body_of(event):
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode("utf-8")
    if len(raw) > 64 * 1024:
        raise ValueError("too large")
    return json.loads(raw or "{}")


def handler(event, context):
    # EventBridge の定期呼び出し
    if event.get("source") == "aws.events" or event.get("check_offline"):
        S, _ = load()
        if core.check_offline(copy.deepcopy(S), CFG):
            run_effects(mutate(lambda S: core.check_offline(S, CFG)))
        return {"ok": True}

    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    path = event.get("rawPath", "/")
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}

    if path == "/g2/feed" and method == "GET":
        if not bearer_ok(headers, "G2_TOKEN"):
            return respond(401, {"error": "bad token"})
        S, _ = load()
        probe = copy.deepcopy(S)
        if core.check_offline(probe, CFG):
            run_effects(mutate(lambda S: core.check_offline(S, CFG)))
            S, _ = load()
        return respond(200, core.feed(S))

    if path == "/g2/act" and method == "POST":
        if not bearer_ok(headers, "G2_TOKEN"):
            return respond(401, {"error": "bad token"})
        try:
            b = body_of(event)
        except ValueError:
            return respond(400, {"error": "bad body"})
        ok, err, fx = mutate(lambda S: core.act(S, CFG, b.get("cardId"), str(b.get("actionId", "")), CFG.operator, "G2"))
        run_effects(fx)
        return respond(200 if ok else 409, {"ok": ok, "error": err})

    if path == "/robot/sync" and method == "POST":
        if not bearer_ok(headers, "ROBOT_TOKEN"):
            return respond(401, {"error": "bad token"})
        try:
            b = body_of(event)
        except ValueError:
            return respond(400, {"error": "bad body"})

        def sync(S):
            fx = core.on_command_results(S, b.get("results"))
            fx += core.on_robot_status(S, CFG, b.get("status"))
            return fx, core.take_commands(S)
        fx, cmds = mutate(sync, skip=unchanged_sync)
        run_effects(fx)
        return respond(200, {"commands": cmds})

    if path == "/telegram" and method == "POST":
        secret = ENV.get("TELEGRAM_WEBHOOK_SECRET", "")
        if not secret or not hmac.compare_digest(headers.get("x-telegram-bot-api-secret-token", ""), secret):
            return respond(401, {"error": "bad secret"})
        try:
            u = body_of(event)
        except ValueError:
            return respond(200, {})
        run_effects(mutate(lambda S: core.on_telegram(S, CFG, u, CHAT_ID)))
        return respond(200, {})

    return respond(404, {"error": "not found"})
