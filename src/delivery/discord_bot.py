"""
Discord notifications: new applications to review (decided in the dashboard) and the skipped-jobs digest.

Setup (one-time):
  1. Go to https://discord.com/developers/applications → New Application
  2. Bot tab → Add Bot → copy the Token → set DISCORD_BOT_TOKEN in .env
  3. OAuth2 → URL Generator → scopes: bot + applications.commands
     → permissions: Send Messages, Read Message History
  4. Open the generated URL → invite the bot to your server
  5. Copy the channel ID (right-click channel → Copy Channel ID) → DISCORD_CHANNEL_ID
"""
from __future__ import annotations

import json
import re

from src.logger import audit, get_logger

log = get_logger(__name__)

_SUPPRESS_EMBEDS = 1 << 2  # message flag: no link previews
_MAX_LISTED = 10


def _field_value(text, limit: int = 1024) -> str:
    """Discord rejects empty embed field values and values over 1024 characters."""
    text = str(text or "").strip() or "—"
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _plain(text) -> str:
    """Third-party text without Discord's markdown characters, so it can't format or hide links."""
    return _field_value(re.sub(r"[\\*_~`|\[\]<>]", "", str(text or "")), limit=80)


def review_message(applications: list[dict], dashboard_url: str) -> str:
    """One notification for all new applications, with a link to the dashboard."""
    count = len(applications)
    lines = [f"**{count} new application{'s' if count != 1 else ''} to review**"]
    for app in applications[:_MAX_LISTED]:
        score = f" ({app['score']:.1f})" if app["score"] is not None else ""
        lines.append(f"- {_plain(app['title'])}, {_plain(app['company'])}{score}")
    if count > _MAX_LISTED:
        lines.append(f"- and {count - _MAX_LISTED} more")
    if dashboard_url:
        lines.append(dashboard_url)
    return "\n".join(lines)


class DiscordDelivery:
    """
    Posts to a Discord channel.

    Args:
        bot_token: Discord bot token (from Developer Portal → Bot).
        channel_id: ID of the channel to post in.
    """

    def __init__(self, bot_token: str, channel_id: str):
        self._token = bot_token
        self._channel_id = str(channel_id)
        self._base_url = "https://discord.com/api/v10"
        self._headers = {
            "Authorization": f"Bot {bot_token}",
        }
        self._http = self._build_client()

    @staticmethod
    def _build_client():
        try:
            import httpx
            return httpx.Client(timeout=30.0)
        except ImportError as exc:
            raise ImportError("httpx is not installed. Run: pip install httpx") from exc

    def send_text(self, text: str) -> str:
        """Send a plain text message that mentions nobody and shows no link previews. Returns message ID."""
        resp = self._http.post(
            f"{self._base_url}/channels/{self._channel_id}/messages",
            headers={**self._headers, "Content-Type": "application/json"},
            content=json.dumps({"content": text, "allowed_mentions": {"parse": []}, "flags": _SUPPRESS_EMBEDS}),
        )
        resp.raise_for_status()
        return str(resp.json()["id"])

    def send_skipped_digest(self, jobs: list[dict]) -> str | None:
        """
        Send a compact digest of recently skipped jobs to Discord.
        Each job gets a Rescue button to queue it for document generation.
        Returns the message ID, or None if no jobs to send.
        """
        if not jobs:
            return None
        jobs = jobs[:10]  # one field and one button per job

        # Build fields — Discord embeds max 25 fields
        fields = []
        for job in jobs:
            score = job.get("score", 0) or 0
            reason = job.get("skip_reason", "low_score") or "low_score"
            tag = {
                "keyword_filter": "filtered", "location": "location", "not_a_job": "not a job",
                "title_filter": "title", "german": "German",
            }.get(reason, f"score {score:.1f}")
            url = job.get("source_url", "")
            value = f"{job.get('company', '?')} | {tag}"
            if url:
                value = f"[{job.get('company', '?')}]({url}) | {tag}"
            fields.append({
                "name": _field_value(job.get("title"), limit=256),
                "value": _field_value(value),
                "inline": False,
            })

        embed = {
            "title": "Skipped Jobs Digest",
            "description": f"Top {len(jobs)} recently skipped jobs. Rescue any that look relevant.",
            "color": 0xFEE75C,  # yellow
            "fields": fields,
            "footer": {"text": "ApplAI Feedback Loop"},
        }

        # One rescue button per job (max 5 per action row, max 5 rows)
        components = []
        for i in range(0, len(jobs), 5):
            row = {
                "type": 1,  # ACTION_ROW
                "components": [
                    {
                        "type": 2,       # BUTTON
                        "style": 2,      # SECONDARY (grey)
                        "label": f"Rescue: {job.get('company', '?')[:30]}",
                        "custom_id": f"rescue_{job['id']}",
                    }
                    for job in jobs[i:i + 5]
                ],
            }
            components.append(row)

        payload = {"embeds": [embed], "components": components}

        resp = self._http.post(
            f"{self._base_url}/channels/{self._channel_id}/messages",
            headers={**self._headers, "Content-Type": "application/json"},
            content=json.dumps(payload),
        )
        resp.raise_for_status()
        msg_id = str(resp.json()["id"])

        audit("skipped_digest_sent", job_count=len(jobs), discord_msg_id=msg_id)
        log.info("Skipped digest sent to Discord | %d jobs | msg_id=%s", len(jobs), msg_id)
        return msg_id

    def close(self) -> None:
        self._http.close()
