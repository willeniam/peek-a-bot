# Peek-a-Bot

See your robot's trouble on Even G2, and fix it with one tap. The team keeps talking on Telegram.

Entry for Heads Up: Even Realities Hackathon (TVM Ventures × Daos Hub, build week Nov 23–29, 2026).
Track: 01 Messaging & News (Telegram). Also entered for Best Telegram integration.

## The problem

I ran an SO-101 robot arm at a 3-day public exhibit (Nov 20–22, 2026). It stopped many times: a USB cable came loose, the motors got hot, the power dipped. Each time, someone had to notice, walk over, read a log on a laptop, and decide what to do. When I was away from the booth, I only found out much later.

The people who run a robot (exhibit staff, lab members, small-factory operators) usually have their hands busy. They should not need to pull out a phone and read a stack trace to know what happened.

## What it does

- The robot PC watches the robot app. When a run stops with an error, it reads the last log lines and guesses the cause from a list of errors that really happened at the exhibit (USB unplugged, motor voltage, overload, hot motors, camera, lost motor communication).
- A short alert goes to a Telegram group: what stopped, the likely cause, what to do, and the log tail. It has an "I'm on it" button.
- Even G2 shows the same alert as one card: `! 11:26  SO-101 stopped (dance)` and `Likely cause: Robot USB cable unplugged`. With a tap on the glasses (or the R1 ring) you pick Ask staff to restart or Dismiss. Ask staff posts a request to the group: what to fix, then restart the task on the robot PC.
- Nobody can start the robot remotely. Someone at the robot fixes the cause and restarts the task there. G2 and the group then see "SO-101 restarted on site". From a distance you can only stop the arm (Stop, Emergency stop), never start it.
- Whatever you do from G2 is posted to the group ("Operator (via G2)"), so everyone sees who handled it.
- Normal messages in the group also show up on G2 as a card, with one-tap replies (Thanks!, On my way).
- When nothing is wrong, G2 shows one status line (IDLE / RUNNING 12s / 20s / STOPPED / OFFLINE) and today's run and alert counts. While the robot runs, a tap opens Stop and Emergency stop.
- If the robot PC or the robot app goes quiet for 15 seconds, the group and G2 get an "offline" alert.

## How it works

```
SO-101 robot app (server.py, HTTP :8765)
        │  status every 1 s / run, stop, estop
robot/bridge.py  (on the robot PC)
        │  POST /robot/sync  (status in, commands out)
AWS Lambda function URL  (relay/lambda_function.py + relay/core.py, state in one DynamoDB item)
        ├── Telegram Bot API  (sendMessage, webhook for messages and button presses)
        └── G2 app  (GET /g2/feed every 1 s, POST /g2/act)
                └── Even G2 through the Even Hub SDK
```

- `relay/core.py` holds all the logic (cause guessing, cards, actions, Telegram text). It is plain Python with no AWS code, so the same file also runs on the PC in local mode.
- The robot PC only makes outgoing HTTPS calls, so it works behind venue Wi-Fi without opening ports.
- Telegram bot token and AWS credentials stay on the server side. The G2 app only holds a relay URL and a token you type in once.
- The G2 app redraws the screen only when the text changes, and switches between a text layout and a text + list layout for cards.

## Repository layout

| Path | What it is |
|---|---|
| `g2-app/` | G2 app (Vite + TypeScript + Even Hub SDK). `src/glasses.ts` draws the screen and reads taps, `src/main.ts` polls the relay, `src/mock.ts` is a fake robot for the simulator. |
| `relay/core.py` | Shared logic for the relay and local mode. |
| `relay/lambda_function.py` | Lambda handler: G2 endpoints, robot sync, Telegram webhook, 1-minute offline check. |
| `relay/template.yaml` | CloudFormation: DynamoDB table, Lambda, function URL, schedule, optional budget alert. |
| `relay/deploy.py` | Creates the stack, uploads the code, sets the Telegram webhook. |
| `robot/bridge.py` | Runs on the robot PC. Connects the robot app to the relay (or runs everything locally). |
| `robot/watch.py`, `robot/monitor.example.json` | Pre-existing, see below. Not used by this entry. |

## Setup

You need Node.js 20.17 or newer, Python 3.10 or newer, and (for the relay) the AWS CLI with a profile that can create CloudFormation stacks.

### 1. Telegram bot

1. Create a bot with @BotFather (`/newbot`) and copy the token.
2. Create a group, add the bot, and send it any message (for example `/status`).
3. Copy `.env.example` to `.env` and fill in `TELEGRAM_BOT_TOKEN` and `G2_TOKEN` (any long random string).
4. Find the group's chat ID and your user ID:

   ```
   python robot/bridge.py --find-chat
   ```

   Put them in `TELEGRAM_CHAT_ID` and `TELEGRAM_ALLOWED_USER_IDS`.

### 2. Relay on AWS

```
python relay/deploy.py --profile <your-aws-profile> --budget-email you@example.com
```

This creates the stack in ap-northeast-1, writes `RELAY_URL`, `ROBOT_TOKEN` and `TELEGRAM_WEBHOOK_SECRET` into `.env`, and points the Telegram webhook at the relay. After a code change, run it again with `--code-only`. The budget alert is optional.

### 3. Robot PC

Start the robot app (`server.py`, separate project), then:

```
python robot/bridge.py --relay
```

If the robot app is not on `http://127.0.0.1:8765`, set `ROBOT_URL` in `.env`.

No robot? Add `--mock`. The fake robot starts a run and fails on purpose after 8 seconds. In the Telegram group, `/run` and `/fail` drive the fake robot.

Local mode without AWS: run `python relay/deploy.py --unhook`, then `python robot/bridge.py` (no `--relay`). The bridge then uses Telegram long polling and serves the G2 endpoints itself on port 8787.

### 4. G2 app

```
cd g2-app
npm install
npm run dev
```

- Simulator: `npm run simulate`
- Real glasses: `npx evenhub qr --url http://<your-ip>:5173` and scan it in the Even Realities App. If the app needs HTTPS, run `cloudflared tunnel --url http://localhost:5173` and use that URL instead.

In the app's settings, enter the relay URL (`RELAY_URL`) and `G2_TOKEN`, then Save. "Demo mode (no robot)" runs a fake robot inside the app and sends nothing to Telegram.

On the glasses: tap to open controls, swipe on the touch area (or use the R1 ring) to choose, tap to confirm, double-tap to exit.

## What existed before Nov 23

The hackathon rules ask entrants to say what existed before Nov 23. This repository's first commit holds only the files below. It was made on Nov 23 before the kickoff (12:00 GST).

| Path | What it is |
|---|---|
| `robot/watch.py` | Copied unchanged from my SO-101 robot exhibit project (private repo). Last modified 2026-11-22. I wrote it to watch the robot remotely during a 3-day exhibit (Nov 20–22, 2026). It polls the robot app's status API, reads run logs, sends alert emails through AWS SNS, sends a CloudWatch heartbeat, and uploads a snapshot page to S3. Comments are in Japanese. |
| `robot/monitor.example.json` | The config for `watch.py`. Account-specific values are replaced with placeholders. |

The SO-101 robot app is a separate, pre-existing project (`server.py`, an HTTP API on port 8765, plus the dance and pick programs it starts). This entry uses it as-is and does not include it. The endpoints used are:

- `GET /api/robot/status`
- `POST /api/robot/run`, `/api/robot/dance`, `/api/robot/go`, `/api/robot/stop`, `/api/robot/estop`

The error patterns in `relay/core.py` come from logs of that exhibit. Everything else in this repository was written during the hackathon. Libraries: Even Hub SDK and CLI, Vite, TypeScript, boto3.
