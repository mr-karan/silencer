#!/usr/bin/env python3.12
"""Silencer – manage Alertmanager silences from Mattermost.

Supports two modes:
  1. Slash command:  /silence <matcher> <duration> <comment>
  2. Bot mention:    Reply to an alert with @silencer silence 2h
"""
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import httpx
from fastapi import FastAPI, Request, HTTPException
import uvicorn
from typing import Optional
import re
import re2
from pydantic import BaseModel, ValidationError
import logging
import os

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

HTTP_TIMEOUT = 10.0  # seconds

SLASH_SUBCOMMANDS = {"create", "cancel", "list", "help"}
BOT_SUBCOMMANDS = {"silence", "cancel", "status", "help"}

SLASH_HELP_TEXT = """\
**Silencer** – manage Alertmanager silences from Mattermost.

**Slash commands:**

| Command | Description |
|---|---|
| `/silence <matcher> <duration> <comment>` | Create a silence (shorthand) |
| `/silence create <matcher> <duration> <comment>` | Create a silence |
| `/silence cancel <silence-id>` | Cancel an active silence |
| `/silence list` | List active silences |
| `/silence help` | Show this help message |

**Bot commands** (reply to an alert notification):

| Command | Description |
|---|---|
| `@silencer silence 2h` | Silence the alert using labels from the parent message |
| `@silencer silence alertname=HighCPU 2h` | Silence with specific matchers only |
| `@silencer cancel` | Cancel silences matching this alert |
| `@silencer status` | Check if this alert is silenced |
| `@silencer help` | Show help |

**Matcher syntax:**
Comma-separated `label=value` pairs. Use `=~` for regex matching.
- `alertname=HighCPU`
- `alertname=HighCPU,severity=critical`
- `alertname=~High.*,env=prod`

**Duration syntax:**
Supports single or compound durations:
- `30m`, `2h`, `1d`, `1w`
- `1h30m`, `1d12h`, `2h15m`"""

BOT_HELP_TEXT = """\
**Silencer** – reply to an alert to manage its silence.

| Command | Description |
|---|---|
| `@silencer silence 2h` | Silence this alert for 2 hours (uses all labels from the alert) |
| `@silencer silence 2h fixing it` | Silence with a comment |
| `@silencer silence alertname=HighCPU 2h` | Silence with specific matchers only |
| `@silencer cancel` | Cancel silences matching this alert's labels |
| `@silencer status` | Check if this alert is currently silenced |
| `@silencer help` | Show this help |

**Duration:** `30m`, `2h`, `1d`, `1w`, or compound like `1h30m`"""

# Labels to exclude when auto-extracting from alert props (these are
# typically internal / not useful for silencing).
EXCLUDED_ALERT_LABELS = frozenset()


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass
class Config:
    MATTERMOST_TOKENS: list[str] = field(default_factory=lambda: [
        token.strip()
        for token in os.environ.get('MATTERMOST_TOKENS', '').split(',')
        if token.strip()
    ])
    MATTERMOST_WEBHOOK_TOKENS: list[str] = field(default_factory=lambda: [
        token.strip()
        for token in os.environ.get('MATTERMOST_WEBHOOK_TOKENS', '').split(',')
        if token.strip()
    ])
    ALERTMANAGER_URL: str = os.environ.get('ALERTMANAGER_URL', 'http://alertmanager:9093')
    MATTERMOST_URL: str = os.environ.get('MATTERMOST_URL', '')
    MATTERMOST_BOT_TOKEN: str = os.environ.get('MATTERMOST_BOT_TOKEN', '')
    HOST: str = os.environ.get('HOST', '0.0.0.0')
    PORT: int = int(os.environ.get('PORT', '7788'))

    @property
    def bot_enabled(self) -> bool:
        return bool(self.MATTERMOST_URL and self.MATTERMOST_BOT_TOKEN)

    def get_approved_users(self) -> Optional[list[str]]:
        """Returns list of approved users if ALLOWED_USERS is set, None otherwise."""
        users = os.environ.get('ALLOWED_USERS')
        if not users:
            return None
        return [u.strip() for u in users.split(',') if u.strip()]


class MattermostCommand(BaseModel):
    token: str
    team_id: str
    team_domain: str
    channel_id: str
    channel_name: str
    user_id: str
    user_name: str
    command: str
    text: str
    response_url: str


class OutgoingWebhookPayload(BaseModel):
    token: str
    team_id: str
    team_domain: str
    channel_id: str
    channel_name: str
    user_id: str
    user_name: str
    post_id: str
    text: str
    trigger_word: str


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def parse_duration(duration_str: str) -> timedelta:
    """Parse duration strings like '2h', '30m', '1d', '1h30m' into timedelta.

    Supports compound durations (e.g. '1h30m', '1d12h').
    """
    units = {
        'm': 'minutes',
        'h': 'hours',
        'd': 'days',
        'w': 'weeks',
    }

    pattern = re.compile(r'(\d+)([mhdw])')
    matches = pattern.findall(duration_str)

    # Verify the matches reconstruct the full string (no junk characters).
    reconstructed = ''.join(f"{v}{u}" for v, u in matches)
    if not matches or reconstructed != duration_str:
        raise ValueError(
            f"Invalid duration `{duration_str}`. "
            "Use `<number><unit>` where unit is **m** (minutes), **h** (hours), **d** (days), **w** (weeks).\n"
            "Compound durations are supported: `1h30m`, `2d6h`."
        )

    kwargs: dict[str, int] = {}
    for value, unit in matches:
        key = units[unit]
        kwargs[key] = kwargs.get(key, 0) + int(value)

    return timedelta(**kwargs)


_MATCHER_RE = re.compile(r'^([a-zA-Z_][a-zA-Z0-9_]*)(!=~|=~|!=|=)(.+)$')


def parse_matchers(matcher_str: str) -> list[dict]:
    """Parse comma-separated matchers into Alertmanager matcher dicts.

    Supports: label=value, label=~regex, label!=value, label!=~regex.
    Raises ValueError with a descriptive message on bad input.
    """
    matchers = []
    for part in matcher_str.split(','):
        part = part.strip()
        if not part:
            continue

        m = _MATCHER_RE.match(part)
        if not m:
            raise ValueError(
                f"Invalid matcher `{part}`.\n"
                "Expected format: `label=value`, `label=~regex`, `label!=value`, or `label!=~regex`.\n"
                "Example: `alertname=HighCPU,severity=critical`"
            )

        name, op, value = m.groups()
        matchers.append({
            "name": name,
            "value": value,
            "isRegex": op in ('=~', '!=~'),
            "isEqual": op in ('=', '=~'),
        })

    if not matchers:
        raise ValueError(
            "No matchers provided.\n"
            "Expected format: `label=value` (comma-separated for multiple).\n"
            "Example: `alertname=HighCPU,severity=critical`"
        )

    return matchers


def labels_to_matchers(labels: dict[str, str]) -> list[dict]:
    """Convert a dict of {label: value} into Alertmanager matcher dicts."""
    return [
        {"name": k, "value": v, "isRegex": False, "isEqual": True}
        for k, v in sorted(labels.items())
        if k not in EXCLUDED_ALERT_LABELS
    ]


def format_matchers(matchers: list[dict]) -> str:
    """Format Alertmanager matcher dicts back into a readable string."""
    parts = []
    for m in matchers:
        name = m.get("name", "?")
        value = m.get("value", "?")
        is_regex = m.get("isRegex", False)
        is_equal = m.get("isEqual", True)
        if is_equal:
            op = "=~" if is_regex else "="
        else:
            op = "!=~" if is_regex else "!="
        parts.append(f"{name}{op}{value}")
    return ", ".join(parts)


def format_dt(dt: datetime) -> str:
    """Format a datetime to a short human-readable UTC string."""
    return dt.strftime("%Y-%m-%d %H:%M UTC")


def _looks_like_duration(s: str) -> bool:
    """Return True if s looks like a valid duration string."""
    return bool(re.match(r'^\d+[mhdw]', s))


def _looks_like_matcher(s: str) -> bool:
    """Return True if s looks like a matcher (contains = operator)."""
    return bool(_MATCHER_RE.match(s))


def extract_labels_from_text(text: str) -> dict[str, str]:
    """Best-effort extraction of alert labels from Markdown-formatted alert text.

    Handles alertmatter's format and other common patterns:
      - **Alertname:** HighCPU         (alertmatter style: bold Title_Cased key)
      - alertname = HighCPU            (spaced around =)
      - `alertname` = `HighCPU`        (backtick-wrapped)
      - | alertname | HighCPU |        (table rows)
      - alertname=HighCPU              (inline key=value)
    """
    labels: dict[str, str] = {}

    # Pattern 1 (primary): alertmatter format "**Key:** value" lines.
    # alertmatter Title-cases keys, so we lower-case them back.
    for m in re.finditer(r'\*\*([A-Za-z_][A-Za-z0-9_]*):\*\*\s*(.+)', text):
        key = m.group(1).lower()
        val = m.group(2).strip()
        # Skip annotation-like fields and metadata lines.
        if val.startswith('[') or val.startswith('http') or 'ago)' in val:
            continue
        labels[key] = val

    # Pattern 2: "- label = value" or "- label: value" style lists.
    for m in re.finditer(
        r'[-*]\s+`?(\w+)`?\s*[=:]\s*`?([^\s`|,]+)`?', text
    ):
        labels.setdefault(m.group(1).lower(), m.group(2))

    # Pattern 3: Table rows "| label | value |".
    for m in re.finditer(
        r'\|\s*`?(\w+)`?\s*\|\s*`?([^|`\n]+?)`?\s*\|', text
    ):
        key, val = m.group(1).strip().lower(), m.group(2).strip()
        if key not in ('label', 'key', 'name', '---', ''):
            labels.setdefault(key, val)

    # Pattern 4: Inline "label=value" (no spaces).
    for m in re.finditer(r'(?<!\w)([a-zA-Z_]\w*)=([^\s,|]+)', text):
        labels.setdefault(m.group(1).lower(), m.group(2))

    return labels


# ---------------------------------------------------------------------------
# Alertmanager API helpers
# ---------------------------------------------------------------------------

def _http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=HTTP_TIMEOUT)


async def am_create_silence(matchers: list[dict], duration: timedelta, comment: str, username: str) -> tuple[str, datetime]:
    """Create a silence in Alertmanager. Returns (silence_id, end_time)."""
    start_time = datetime.now(timezone.utc)
    end_time = start_time + duration

    silence_data = {
        "matchers": matchers,
        "startsAt": start_time.isoformat(),
        "endsAt": end_time.isoformat(),
        "createdBy": f"mattermost-bot:{username}",
        "comment": f"{comment} (created-by: {username})",
    }

    async with _http_client() as client:
        try:
            response = await client.post(
                f"{config.ALERTMANAGER_URL}/api/v2/silences",
                json=silence_data,
            )
            response.raise_for_status()
        except httpx.ConnectError:
            raise ConnectionError("Could not connect to Alertmanager. Is it running?")
        except httpx.TimeoutException:
            raise ConnectionError("Alertmanager request timed out. Try again later.")
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(
                f"Alertmanager returned HTTP {exc.response.status_code}: {exc.response.text}"
            )
        return response.json()["silenceID"], end_time


async def am_cancel_silence(silence_id: str) -> None:
    """Delete (expire) a silence in Alertmanager by its ID."""
    async with _http_client() as client:
        try:
            response = await client.delete(
                f"{config.ALERTMANAGER_URL}/api/v2/silence/{silence_id}",
            )
            response.raise_for_status()
        except httpx.ConnectError:
            raise ConnectionError("Could not connect to Alertmanager. Is it running?")
        except httpx.TimeoutException:
            raise ConnectionError("Alertmanager request timed out. Try again later.")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                raise ValueError(
                    f"Silence `{silence_id}` not found. It may have already expired or the ID is incorrect.\n"
                    "Use `/silence list` to see active silences."
                )
            raise RuntimeError(
                f"Alertmanager returned HTTP {exc.response.status_code}: {exc.response.text}"
            )


async def am_list_silences() -> list[dict]:
    """Fetch active silences from Alertmanager."""
    async with _http_client() as client:
        try:
            response = await client.get(
                f"{config.ALERTMANAGER_URL}/api/v2/silences",
            )
            response.raise_for_status()
        except httpx.ConnectError:
            raise ConnectionError("Could not connect to Alertmanager. Is it running?")
        except httpx.TimeoutException:
            raise ConnectionError("Alertmanager request timed out. Try again later.")
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(
                f"Alertmanager returned HTTP {exc.response.status_code}: {exc.response.text}"
            )

    silences = response.json()
    return [s for s in silences if s.get("status", {}).get("state") == "active"]


def _silence_matches_labels(silence: dict, labels: dict[str, str]) -> bool:
    """Check whether every silence matcher matches the supplied labels."""
    matchers = silence.get("matchers")
    if not isinstance(matchers, list):
        return False

    for matcher in matchers:
        if not isinstance(matcher, dict):
            return False
        name = matcher.get("name")
        value = matcher.get("value")
        is_regex = matcher.get("isRegex")
        is_equal = matcher.get("isEqual")
        if not isinstance(name, str) or not isinstance(value, str):
            return False
        if not isinstance(is_regex, bool) or not isinstance(is_equal, bool):
            return False
        label_value = labels.get(name, "")
        if not isinstance(label_value, str):
            return False
        if is_regex:
            try:
                matches = re2.fullmatch(value, label_value) is not None
            except re2.error:
                return False
            if matches != is_equal:
                return False
        elif (label_value == value) != is_equal:
            return False
    return True


# ---------------------------------------------------------------------------
# Mattermost API helpers
# ---------------------------------------------------------------------------

async def mm_get_post(post_id: str) -> dict:
    """Fetch a Mattermost post by ID using the bot token."""
    async with _http_client() as client:
        try:
            response = await client.get(
                f"{config.MATTERMOST_URL}/api/v4/posts/{post_id}",
                headers={"Authorization": f"Bearer {config.MATTERMOST_BOT_TOKEN}"},
            )
            response.raise_for_status()
        except httpx.ConnectError:
            raise ConnectionError("Could not connect to Mattermost API.")
        except httpx.TimeoutException:
            raise ConnectionError("Mattermost API request timed out.")
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(f"Mattermost API returned HTTP {exc.response.status_code}")
    return response.json()


async def mm_reply(channel_id: str, root_id: str, message: str) -> None:
    """Post a reply in a Mattermost thread using the bot token."""
    async with _http_client() as client:
        try:
            response = await client.post(
                f"{config.MATTERMOST_URL}/api/v4/posts",
                headers={"Authorization": f"Bearer {config.MATTERMOST_BOT_TOKEN}"},
                json={
                    "channel_id": channel_id,
                    "root_id": root_id,
                    "message": message,
                },
            )
            response.raise_for_status()
        except httpx.ConnectError:
            raise ConnectionError("Could not connect to Mattermost API.")
        except httpx.TimeoutException:
            raise ConnectionError("Mattermost API request timed out.")
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(f"Mattermost API returned HTTP {exc.response.status_code}")


def extract_labels_from_post(post: dict) -> dict[str, str]:
    """Extract alert labels from a Mattermost post.

    Tries multiple methods in order of reliability:
      1. Structured props.alert_data (alertmatter >=0.3 with silencer support)
      2. Attachment field Markdown parsing (alertmatter format: **Key:** value)
      3. Message text parsing (generic fallback)
    """
    props = post.get("props") or {}

    # Method 1: Structured alert_data (set by alertmatter).
    # Format: {"alerts": [{"labels": {...}, "status": "...", "fingerprint": "..."}],
    #          "group_labels": {...}, "common_labels": {...}}
    alert_data = props.get("alert_data")
    if isinstance(alert_data, dict):
        alerts = alert_data.get("alerts")
        if isinstance(alerts, list) and alerts:
            # Merge labels from all alerts in the group. For grouped alerts,
            # common_labels gives us the shared set; individual alert labels
            # give us the full picture.
            labels: dict[str, str] = {}
            common = alert_data.get("common_labels")
            if isinstance(common, dict) and common:
                labels.update({k: str(v) for k, v in common.items()})
            else:
                # If no common_labels, use the first alert's labels.
                first = alerts[0]
                first_labels = first.get("labels")
                if isinstance(first_labels, dict):
                    labels.update({k: str(v) for k, v in first_labels.items()})
            if labels:
                return labels

    # Method 2: Parse attachment fields (alertmatter Markdown format).
    # alertmatter puts labels in the second attachment field (index 1) as
    # "**Title_Cased_Key:** value\n" lines.
    attachments = props.get("attachments") or []
    labels = {}
    for att in attachments:
        fields = att.get("fields") or []
        for fld in fields:
            if fld.get("title", "").strip():
                continue
            fld_value = fld.get("value", "")
            if fld_value:
                labels.update(extract_labels_from_text(fld_value))

    if labels:
        return labels

    # Method 3: Parse the message text (generic fallback).
    message = post.get("message", "")
    if message:
        return extract_labels_from_text(message)

    return {}


# ---------------------------------------------------------------------------
# Response helpers
# ---------------------------------------------------------------------------

def _ephemeral(text: str) -> dict:
    return {"response_type": "ephemeral", "text": text}


def _in_channel(text: str) -> dict:
    return {"response_type": "in_channel", "text": text}


def _comment(text: str) -> dict:
    """Response type for outgoing webhooks that replies in thread."""
    return {"response_type": "comment", "text": text}


# ---------------------------------------------------------------------------
# Slash command handlers
# ---------------------------------------------------------------------------

async def slash_create(args: list[str], username: str) -> dict:
    """Handle: /silence [create] <matcher> <duration> <comment>"""
    if len(args) < 3:
        return _ephemeral(
            "**Usage:** `/silence <matcher> <duration> <comment>`\n\n"
            "**Example:** `/silence alertname=HighCPU,severity=critical 2h CPU alert silenced`\n\n"
            "Type `/silence help` for full documentation."
        )

    matcher_str = args[0]
    duration_str = args[1]
    comment = " ".join(args[2:])

    matchers = parse_matchers(matcher_str)
    duration = parse_duration(duration_str)
    silence_id, end_time = await am_create_silence(matchers, duration, comment, username)

    response_text = (
        f"**Silence created successfully.**\n"
        f"| | |\n|---|---|\n"
        f"| **ID** | `{silence_id}` |\n"
        f"| **Matchers** | `{format_matchers(matchers)}` |\n"
        f"| **Duration** | {duration_str} |\n"
        f"| **Expires at** | {format_dt(end_time)} |\n"
        f"| **Comment** | {comment} |\n"
        f"| **Created by** | {username} |\n\n"
        f"To cancel: `/silence cancel {silence_id}`"
    )
    logger.info(f"Created silence {silence_id} matcher={matcher_str} duration={duration_str} user={username}")
    return _in_channel(response_text)


async def slash_cancel(args: list[str], username: str) -> dict:
    """Handle: /silence cancel <silence-id>"""
    if not args:
        return _ephemeral(
            "**Usage:** `/silence cancel <silence-id>`\n\n"
            "Use `/silence list` to find active silence IDs."
        )

    silence_id = args[0]
    await am_cancel_silence(silence_id)

    logger.info(f"Cancelled silence {silence_id} by user={username}")
    return _in_channel(
        f"**Silence cancelled.**\n"
        f"| | |\n|---|---|\n"
        f"| **ID** | `{silence_id}` |\n"
        f"| **Cancelled by** | {username} |"
    )


async def slash_list(_args: list[str], _username: str) -> dict:
    """Handle: /silence list"""
    silences = await am_list_silences()

    if not silences:
        return _ephemeral("No active silences found.")

    lines = [f"**Active silences ({len(silences)}):**\n"]
    lines.append("| ID | Matchers | Expires | Created by | Comment |")
    lines.append("|---|---|---|---|---|")

    for s in silences:
        sid = s.get("id", "?")
        short_id = f"`{sid[:8]}...`" if len(sid) > 12 else f"`{sid}`"
        matchers_str = format_matchers(s.get("matchers", []))
        created_by = s.get("createdBy", "?")
        comment = s.get("comment", "")
        if len(comment) > 40:
            comment = comment[:37] + "..."
        ends_at_str = s.get("endsAt", "")
        try:
            ends_at = datetime.fromisoformat(ends_at_str.replace("Z", "+00:00"))
            expires = format_dt(ends_at)
        except (ValueError, AttributeError):
            expires = ends_at_str

        lines.append(f"| {short_id} | {matchers_str} | {expires} | {created_by} | {comment} |")

    lines.append(f"\nTo cancel: `/silence cancel <id>`")
    return _ephemeral("\n".join(lines))


async def slash_help(_args: list[str], _username: str) -> dict:
    """Handle: /silence help"""
    return _ephemeral(SLASH_HELP_TEXT)


# ---------------------------------------------------------------------------
# Bot (outgoing webhook) handlers
# ---------------------------------------------------------------------------

async def bot_silence(args: list[str], username: str, channel_id: str, root_id: str, parent_labels: dict[str, str]) -> str:
    """Handle: @silencer silence [matcher] <duration> [comment]

    args has already had the trigger word and 'silence' stripped.
    e.g. for '@silencer silence alertname=HighCPU 2h fixing', args = ['alertname=HighCPU', '2h', 'fixing']
    e.g. for '@silencer silence 2h', args = ['2h']
    """
    if not args:
        return (
            "**Usage:** `@silencer silence <duration> [comment]`\n\n"
            "**Examples:**\n"
            "- `@silencer silence 2h` – silence using all labels from the alert\n"
            "- `@silencer silence alertname=HighCPU 2h fixing it` – silence specific matchers\n"
        )

    # Determine if the first arg is a matcher or a duration.
    if _looks_like_matcher(args[0]):
        matcher_str = args[0]
        matchers = parse_matchers(matcher_str)
        remaining = args[1:]
    elif parent_labels:
        matchers = labels_to_matchers(parent_labels)
        remaining = args
    else:
        return (
            "**Error:** Could not extract alert labels from the parent message.\n"
            "Please specify matchers explicitly: `@silencer silence alertname=HighCPU 2h`"
        )

    if not remaining or not _looks_like_duration(remaining[0]):
        return (
            "**Error:** Missing duration.\n"
            "**Usage:** `@silencer silence [matcher] <duration> [comment]`\n"
            "**Example:** `@silencer silence 2h investigating`"
        )

    duration_str = remaining[0]
    comment = " ".join(remaining[1:]) if len(remaining) > 1 else "Silenced via Mattermost"

    duration = parse_duration(duration_str)
    silence_id, end_time = await am_create_silence(matchers, duration, comment, username)

    logger.info(f"[bot] Created silence {silence_id} matchers={format_matchers(matchers)} duration={duration_str} user={username}")
    return (
        f"**Silence created.**\n"
        f"| | |\n|---|---|\n"
        f"| **ID** | `{silence_id}` |\n"
        f"| **Matchers** | `{format_matchers(matchers)}` |\n"
        f"| **Duration** | {duration_str} |\n"
        f"| **Expires at** | {format_dt(end_time)} |\n"
        f"| **Comment** | {comment} |\n"
        f"| **Created by** | {username} |\n\n"
        f"To cancel: `@silencer cancel` or `/silence cancel {silence_id}`"
    )


async def bot_cancel(args: list[str], username: str, channel_id: str, root_id: str, parent_labels: dict[str, str]) -> str:
    """Handle: @silencer cancel for silences matching the parent alert."""
    if args and args[0].lower() == "all":
        return (
            "**Error:** `@silencer cancel all` is not supported.\n"
            "Use `/silence list` to find a silence ID, then `/silence cancel <id>` "
            "to cancel it."
        )

    silences = await am_list_silences()
    if not silences:
        return "No active silences found."

    if not parent_labels:
        return (
            "**Error:** Could not extract alert labels from the parent message.\n"
            "Use `/silence list` to find a silence ID, then `/silence cancel <id>` "
            "to cancel it."
        )
    targets = [s for s in silences if _silence_matches_labels(s, parent_labels)]

    if not targets:
        return "No matching silences found for this alert's labels."

    cancelled = []
    errors = []
    for s in targets:
        sid = s.get("id", "?")
        try:
            await am_cancel_silence(sid)
            cancelled.append(sid)
        except Exception as e:
            errors.append(f"`{sid}`: {e}")

    lines = []
    if cancelled:
        lines.append(f"**Cancelled {len(cancelled)} silence(s):**")
        for sid in cancelled:
            lines.append(f"- `{sid}`")
        logger.info(f"[bot] Cancelled {len(cancelled)} silences by user={username}: {cancelled}")

    if errors:
        lines.append(f"\n**Failed to cancel {len(errors)} silence(s):**")
        for err in errors:
            lines.append(f"- {err}")

    return "\n".join(lines)


async def bot_status(_args: list[str], _username: str, channel_id: str, root_id: str, parent_labels: dict[str, str]) -> str:
    """Handle: @silencer status"""
    if not parent_labels:
        return (
            "**Error:** Could not extract alert labels from the parent message.\n"
            "Use `/silence list` to see all active silences."
        )

    silences = await am_list_silences()
    matching = [s for s in silences if _silence_matches_labels(s, parent_labels)]

    if not matching:
        labels_str = ", ".join(f"`{k}={v}`" for k, v in sorted(parent_labels.items()))
        return f"This alert is **not silenced**.\nLabels: {labels_str}"

    lines = [f"**This alert is silenced** ({len(matching)} matching silence(s)):\n"]
    for s in matching:
        sid = s.get("id", "?")
        ends_at_str = s.get("endsAt", "")
        try:
            ends_at = datetime.fromisoformat(ends_at_str.replace("Z", "+00:00"))
            expires = format_dt(ends_at)
        except (ValueError, AttributeError):
            expires = ends_at_str
        created_by = s.get("createdBy", "?")
        comment = s.get("comment", "")
        lines.append(f"- `{sid[:12]}...` expires **{expires}** by {created_by}")
        if comment:
            lines.append(f"  _{comment}_")

    return "\n".join(lines)


async def bot_help(_args: list[str], _username: str, channel_id: str, root_id: str, parent_labels: dict[str, str]) -> str:
    """Handle: @silencer help"""
    return BOT_HELP_TEXT


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

app = FastAPI()
logger = logging.getLogger(__name__)
config = Config()


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/silence")
async def handle_silence_command(request: Request):
    """Slash command endpoint: /silence ..."""
    form_data = await request.form()
    command = MattermostCommand(**form_data)

    # Verify token.
    if not config.MATTERMOST_TOKENS:
        logger.error("No Mattermost tokens configured")
        raise HTTPException(status_code=500, detail="No Mattermost tokens configured")
    if command.token not in config.MATTERMOST_TOKENS:
        logger.warning(f"Invalid token received from user: {command.user_name}")
        raise HTTPException(status_code=401, detail="Invalid token")

    # Verify user if ALLOWED_USERS is set.
    approved_users = config.get_approved_users()
    if approved_users is not None and command.user_name not in approved_users:
        return _ephemeral("You are not authorized to manage silences.")

    try:
        args = command.text.split()

        if not args:
            return await slash_help([], command.user_name)

        subcommand = args[0].lower()
        if subcommand in SLASH_SUBCOMMANDS:
            remaining = args[1:]
        else:
            subcommand = "create"
            remaining = args

        handlers = {
            "create": slash_create,
            "cancel": slash_cancel,
            "list": slash_list,
            "help": slash_help,
        }

        handler = handlers[subcommand]
        return await handler(remaining, command.user_name)

    except (ValueError, ConnectionError, RuntimeError) as e:
        logger.error(f"Error in silence command: {e}")
        return _ephemeral(f"**Error:** {e}")
    except Exception as e:
        logger.exception("Unexpected error processing silence command")
        return _ephemeral(
            f"**Unexpected error:** {e}\n\n"
            "If this persists, check Alertmanager connectivity and configuration."
        )


@app.post("/webhook")
async def handle_outgoing_webhook(request: Request):
    """Outgoing webhook endpoint for @silencer bot mentions."""
    try:
        content_type = request.headers.get("content-type", "").split(";", 1)[0].lower()
        payload_data = await request.json() if content_type == "application/json" else await request.form()
        payload = OutgoingWebhookPayload(**payload_data)
    except (TypeError, ValueError, ValidationError) as exc:
        raise HTTPException(status_code=422, detail="Invalid outgoing webhook payload") from exc

    # Verify token.
    if not config.MATTERMOST_WEBHOOK_TOKENS:
        logger.error("No Mattermost webhook tokens configured")
        raise HTTPException(status_code=500, detail="No Mattermost webhook tokens configured")
    if payload.token not in config.MATTERMOST_WEBHOOK_TOKENS:
        logger.warning(f"Invalid webhook token from user: {payload.user_name}")
        raise HTTPException(status_code=401, detail="Invalid webhook token")

    if not config.bot_enabled:
        return _comment(
            "**Error:** Bot mode is not configured. "
            "Set `MATTERMOST_URL` and `MATTERMOST_BOT_TOKEN` environment variables."
        )

    # Verify user if ALLOWED_USERS is set.
    approved_users = config.get_approved_users()
    if approved_users is not None and payload.user_name not in approved_users:
        return _comment("You are not authorized to manage silences.")

    try:
        # Strip the trigger word and parse the subcommand.
        text = payload.text.strip()
        # Remove the trigger word (e.g., "@silencer" or "silencer").
        trigger = payload.trigger_word.strip()
        if text.lower().startswith(trigger.lower()):
            text = text[len(trigger):].strip()

        args = text.split()

        # Fetch the triggering post to find the thread root.
        post = await mm_get_post(payload.post_id)
        root_id = post.get("root_id", "")

        # Extract labels from the parent alert post.
        parent_labels: dict[str, str] = {}
        if root_id:
            parent_post = await mm_get_post(root_id)
            parent_labels = extract_labels_from_post(parent_post)

        # The root_id for replying: if we're already in a thread, use that root.
        # If not in a thread, reply under the triggering post itself.
        reply_root = root_id or payload.post_id

        if not args:
            result = await bot_help([], payload.user_name, payload.channel_id, reply_root, parent_labels)
            await mm_reply(payload.channel_id, reply_root, result)
            return {"text": ""}

        subcommand = args[0].lower()
        remaining = args[1:]

        if subcommand not in BOT_SUBCOMMANDS:
            result = (
                f"Unknown command `{subcommand}`.\n\n"
                + await bot_help([], payload.user_name, payload.channel_id, reply_root, parent_labels)
            )
            await mm_reply(payload.channel_id, reply_root, result)
            return {"text": ""}

        bot_handlers = {
            "silence": bot_silence,
            "cancel": bot_cancel,
            "status": bot_status,
            "help": bot_help,
        }

        handler = bot_handlers[subcommand]
        result = await handler(remaining, payload.user_name, payload.channel_id, reply_root, parent_labels)

        # Reply in the thread via the API (not the webhook response) so the
        # bot identity is used and it appears as a proper threaded reply.
        await mm_reply(payload.channel_id, reply_root, result)

        # Return empty text so the outgoing webhook doesn't double-post.
        return {"text": ""}

    except (ValueError, ConnectionError, RuntimeError) as e:
        logger.error(f"[bot] Error: {e}")
        # Try to reply in thread; fall back to webhook response.
        try:
            post = await mm_get_post(payload.post_id)
            reply_root = post.get("root_id", "") or payload.post_id
            await mm_reply(payload.channel_id, reply_root, f"**Error:** {e}")
            return {"text": ""}
        except Exception:
            return _comment(f"**Error:** {e}")
    except Exception as e:
        logger.exception("[bot] Unexpected error")
        return _comment(
            f"**Unexpected error:** {e}\n\n"
            "If this persists, check the bot configuration."
        )


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        handlers=[logging.StreamHandler()],
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    )
    uvicorn.run(app, host=config.HOST, port=config.PORT, log_level="info")
