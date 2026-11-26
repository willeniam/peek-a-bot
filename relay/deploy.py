"""中継サーバーを AWS に置く

  python relay/deploy.py --profile headsup [--budget-email you@example.com]
      1. 合言葉（ROBOT_TOKEN・TELEGRAM_WEBHOOK_SECRET）を作って .env に書き足す
      2. CloudFormation で DynamoDB・Lambda・関数 URL・1 分ごとの見回り・（任意で）予算アラートを作る
      3. relay/*.py を Lambda に上げる
      4. 関数 URL を .env の RELAY_URL に書き、Telegram の webhook をそこへ向ける
  python relay/deploy.py --profile headsup --code-only    コードだけ上げ直す
  python relay/deploy.py --unhook                         Telegram の webhook を外す（PC だけで動かすとき）
  python relay/deploy.py --set-webhook <関数 URL>         ブラウザで作ったとき: RELAY_URL を書き、webhook を向ける
  python relay/deploy.py --zip                            ブラウザで上げる zip（relay/relay.zip）を作る
"""
from __future__ import annotations

import argparse
import io
import json
import secrets
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
ENV_PATH = ROOT / ".env"
STACK = "peek-a-bot"
REGION = "ap-northeast-1"


def read_env():
    env = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8-sig").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def set_env(key, value):
    """.env の key を value にする"""
    lines = ENV_PATH.read_text(encoding="utf-8-sig").splitlines() if ENV_PATH.exists() else []
    for i, line in enumerate(lines):
        if line.split("=", 1)[0].strip() == key:
            lines[i] = f"{key}={value}"
            break
    else:
        lines.append(f"{key}={value}")
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def aws(profile, *args, capture=True):
    exe = shutil.which("aws") or "aws"
    cmd = [exe, *args, "--profile", profile, "--region", REGION]
    if capture:
        cmd += ["--output", "json"]
    res = subprocess.run(cmd, capture_output=capture, text=True)
    if res.returncode != 0:
        sys.exit(f"aws {' '.join(args[:2])} に失敗しました:\n{res.stderr if capture else ''}")
    return json.loads(res.stdout) if capture and res.stdout.strip() else None


def telegram(token, method, **params):
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", data=json.dumps(params).encode(),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode("utf-8"))


def build_zip():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name in ("lambda_function.py", "core.py"):
            z.write(HERE / name, name)
    return buf.getvalue()


def main():
    ap = argparse.ArgumentParser(description="中継サーバーを AWS に置く")
    ap.add_argument("--profile", default="headsup", help="AWS CLI のプロファイル（default は使わない）")
    ap.add_argument("--budget-email", default="", help="月の料金が予算の 80%% を超えたらメールする宛先")
    ap.add_argument("--budget-usd", default="5")
    ap.add_argument("--code-only", action="store_true", help="コードだけ上げ直す")
    ap.add_argument("--unhook", action="store_true", help="Telegram の webhook を外す")
    ap.add_argument("--set-webhook", metavar="URL", help="ブラウザで作った関数 URL を .env に書き、webhook を向ける")
    ap.add_argument("--zip", action="store_true", help="relay/relay.zip を作るだけ")
    args = ap.parse_args()

    if args.zip:
        (HERE / "relay.zip").write_bytes(build_zip())
        print(f"作りました: {HERE / 'relay.zip'}")
        return

    env = read_env()
    token = env.get("TELEGRAM_BOT_TOKEN")
    if not token:
        sys.exit(".env に TELEGRAM_BOT_TOKEN がありません")
    if args.unhook:
        print(telegram(token, "deleteWebhook"))
        return
    if args.set_webhook:
        return hook(env, token, args.set_webhook.rstrip("/"))
    if args.profile == "default":
        sys.exit("default プロファイルは使いません（別のアカウントです）。--profile で勉強用のものを指定してください。")

    me = aws(args.profile, "sts", "get-caller-identity")
    print(f"AWS アカウント {me['Account']} に置きます（{me['Arn']}）")

    for key in ("ROBOT_TOKEN", "TELEGRAM_WEBHOOK_SECRET"):
        if not env.get(key):
            env[key] = secrets.token_urlsafe(30)
            set_env(key, env[key])
            print(f".env に {key} を作って書きました")
    for key in ("TELEGRAM_CHAT_ID", "G2_TOKEN"):
        if not env.get(key):
            sys.exit(f".env に {key} がありません")

    if not args.code_only:
        print("CloudFormation で作っています（初回は数分かかります）...")
        params = {
            "TelegramBotToken": token, "TelegramChatId": env["TELEGRAM_CHAT_ID"],
            "TelegramAllowedUserIds": env.get("TELEGRAM_ALLOWED_USER_IDS", ""),
            "TelegramWebhookSecret": env["TELEGRAM_WEBHOOK_SECRET"], "G2Token": env["G2_TOKEN"],
            "RobotToken": env["ROBOT_TOKEN"], "OperatorName": env.get("G2_OPERATOR_NAME") or "Operator",
            "BudgetEmail": args.budget_email, "BudgetUsd": args.budget_usd,
        }
        aws(args.profile, "cloudformation", "deploy", "--stack-name", STACK,
            "--template-file", str(HERE / "template.yaml"), "--capabilities", "CAPABILITY_IAM",
            "--no-fail-on-empty-changeset",
            "--parameter-overrides", *[f"{k}={v}" for k, v in params.items()], capture=False)

    out = aws(args.profile, "cloudformation", "describe-stacks", "--stack-name", STACK)
    outputs = {o["OutputKey"]: o["OutputValue"] for o in out["Stacks"][0].get("Outputs", [])}
    fn, url = outputs["FunctionName"], outputs["RelayUrl"].rstrip("/")

    print("コードを上げています...")
    with tempfile.TemporaryDirectory() as d:
        zpath = Path(d) / "relay.zip"
        zpath.write_bytes(build_zip())
        aws(args.profile, "lambda", "update-function-code", "--function-name", fn, "--zip-file", f"fileb://{zpath}")
    aws(args.profile, "lambda", "wait", "function-updated", "--function-name", fn, capture=False)

    hook(env, token, url)


def hook(env, token, url):
    if not env.get("TELEGRAM_WEBHOOK_SECRET"):
        sys.exit(".env に TELEGRAM_WEBHOOK_SECRET がありません")
    set_env("RELAY_URL", url)
    res = telegram(token, "setWebhook", url=f"{url}/telegram", secret_token=env["TELEGRAM_WEBHOOK_SECRET"],
                   allowed_updates=["message", "callback_query"], drop_pending_updates=True)
    print(f"Telegram の webhook: {res.get('description')}")
    print(f"\nできました。RELAY_URL を .env に書きました: {url}")
    print("ロボット PC で: python robot/bridge.py --relay   （ロボットなしなら --mock も付ける）")
    print("G2 アプリの Robot PC 欄には RELAY_URL と G2_TOKEN を入れます。")


if __name__ == "__main__":
    main()
