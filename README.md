# silencer

A Mattermost bot for managing Alertmanager silences. Supports two modes:

1. **Slash commands** – `/silence alertname=HighCPU 2h investigating`
2. **Bot replies** – reply to an alert notification with `@silencer silence 2h`

Works with [alertmatter](https://github.com/mr-karan/alertmatter) for automatic label extraction from alert posts.

## Features

- **Reply-to-silence** – reply to an alert with `@silencer silence 2h` and it auto-extracts labels from the alert
- Create, cancel, and list Alertmanager silences from Mattermost
- Check silence status of an alert with `@silencer status`
- Cancel all silences matching an alert with `@silencer cancel`
- Flexible duration format with compound support (`1h30m`)
- Matcher validation with regex support (`=~`, `!=`, `!=~`)
- Secure token-based authentication with optional user allowlist
- Health check endpoint for container orchestration

## Installation

```yaml
services:
  silencer:
    container_name: silencer
    image: mrkaran/silencer:latest
    ports:
      - 7788:7788
    environment:
      - MATTERMOST_TOKENS=slash-cmd-token
      - MATTERMOST_WEBHOOK_TOKENS=outgoing-webhook-token
      - ALERTMANAGER_URL=https://username:password@alertmanager-url
      - MATTERMOST_URL=https://mattermost.example.com
      - MATTERMOST_BOT_TOKEN=your-bot-token
      - ALLOWED_USERS=user1,user2  # Optional
    restart: always
```

## Configuration

| Variable | Required | Default | Description |
|---|---|---|---|
| `MATTERMOST_TOKENS` | For slash commands | – | Comma-separated slash-command tokens |
| `MATTERMOST_WEBHOOK_TOKENS` | For bot mode | – | Comma-separated outgoing-webhook tokens |
| `ALERTMANAGER_URL` | Yes | `http://alertmanager:9093` | Alertmanager API endpoint |
| `MATTERMOST_URL` | For bot mode | – | Mattermost server URL (e.g. `https://mattermost.example.com`) |
| `MATTERMOST_BOT_TOKEN` | For bot mode | – | Bot account access token |
| `HOST` | No | `0.0.0.0` | Bind address |
| `PORT` | No | `7788` | Listen port |
| `ALLOWED_USERS` | No | – | Comma-separated usernames allowed to manage silences |

## Setup

### 1. Slash command (manual silences)

In Mattermost, create a slash command:

- **Command:** `/silence`
- **Request URL:** `http://silencer:7788/silence`
- **Request Method:** POST

Copy the token into `MATTERMOST_TOKENS`.

### 2. Bot account (reply-to-alert)

1. In Mattermost, go to **Integrations > Bot Accounts > Add Bot Account**
2. Give it the username `silencer` and copy the access token into `MATTERMOST_BOT_TOKEN`
3. Set `MATTERMOST_URL` to your Mattermost server URL
4. Add the bot to every alert channel. It must be allowed to read posts and create thread replies there.

### 3. Outgoing webhook (triggers the bot)

1. In Mattermost, go to **Integrations > Outgoing Webhooks > Add**
2. Set **Trigger Word:** `@silencer`
3. Set **Callback URL:** `http://silencer:7788/webhook`
4. Set **Channel:** your alerts channel (or leave blank for all public channels)
5. Copy the token and add it to `MATTERMOST_WEBHOOK_TOKENS`

### 4. alertmatter (recommended)

If you use [alertmatter](https://github.com/mr-karan/alertmatter) as your Alertmanager-to-Mattermost bridge, update to the latest version. It now stores structured alert labels in the Mattermost post's `props.alert_data` field, which silencer reads directly for reliable label extraction.

Silencer also works with older alertmatter versions by parsing the Markdown-formatted attachment fields as a fallback.

## Usage

### Slash commands

| Command | Description |
|---|---|
| `/silence <matcher> <duration> <comment>` | Create a silence |
| `/silence cancel <silence-id>` | Cancel a silence by ID |
| `/silence list` | List active silences |
| `/silence help` | Show help |

### Bot commands (reply to an alert)

| Command | Description |
|---|---|
| `@silencer silence 2h` | Silence using all labels from the alert |
| `@silencer silence 2h investigating it` | Silence with a comment |
| `@silencer silence alertname=HighCPU 2h` | Silence with specific matchers only |
| `@silencer cancel` | Cancel silences matching this alert |
| `@silencer status` | Check if this alert is currently silenced |
| `@silencer help` | Show help |

### Matcher syntax

| Operator | Meaning | Example |
|---|---|---|
| `=` | Exact match | `alertname=HighCPU` |
| `=~` | Regex match | `alertname=~High.*` |
| `!=` | Not equal | `severity!=info` |
| `!=~` | Negative regex | `instance!=~test-.*` |

### Duration syntax

Single or compound: `30m`, `2h`, `1d`, `1w`, `1h30m`, `1d12h`

### Examples

```
# Slash commands
/silence alertname=HighCPU 2h investigating CPU spike
/silence create alertname=HighCPU,severity=critical 1h30m TICK-123
/silence cancel abc-123-def
/silence list

# Bot replies (in an alert thread)
@silencer silence 2h
@silencer silence alertname=HighCPU 2h fixing it
@silencer cancel
@silencer status
```

## How it works

```
                         Mattermost
                             |
   Alert fires:              |
   Alertmanager ──webhook──> alertmatter ──incoming webhook──> Alert post
                             |                                 (with props.alert_data)
                             |
   User replies:             |
   "@silencer silence 2h" ───|──outgoing webhook──> Silencer (/webhook)
                             |                         |
                             |    1. GET /api/v4/posts/{reply_id} -> get root_id
                             |    2. GET /api/v4/posts/{root_id}  -> get alert labels
                             |    3. POST Alertmanager /api/v2/silences
                             |    4. POST /api/v4/posts (reply in thread)
                             |                         |
                             |<────── "Silence created" |
```

## Development

```bash
make install     # uv sync
make run         # uv run python main.py
make test        # uv run pytest test_main.py -v
```

## Health Check

```
GET /health → {"status": "ok"}
```
