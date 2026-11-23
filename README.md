# evenhackathon2026

Entry for Heads Up: Even Realities Hackathon (TVM Ventures × Daos Hub, build week Nov 23–29, 2026).

Work in progress. Setup and usage will be added during the build week.

## What existed before Nov 23

The hackathon rules ask entrants to say what existed before Nov 23. This repository's first commit holds only the files below. It was made on Nov 23 before the kickoff (12:00 GST).

| Path | What it is |
|---|---|
| `robot/watch.py` | Copied unchanged from my SO-101 robot exhibit project (private repo). Last modified 2026-11-22. I wrote it to watch the robot remotely during a 3-day exhibit (Nov 20–22, 2026). It polls the robot app's status API, reads run logs, sends alert emails through AWS SNS, sends a CloudWatch heartbeat, and uploads a snapshot page to S3. Comments are in Japanese. |
| `robot/monitor.example.json` | The config for `watch.py`. Account-specific values are replaced with placeholders. |

The SO-101 robot app is a separate, pre-existing project (`server.py`, an HTTP API on port 8765). This entry uses it as-is and does not include it. The endpoints used are:

- `GET /api/robot/status`
- `POST /api/robot/run`, `/api/robot/go`, `/api/robot/stop`, `/api/robot/estop`

Everything else in this repository is written during the hackathon.
