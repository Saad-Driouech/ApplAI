"""Tests for Discord payload construction (no network calls)."""
import json
from unittest import mock

from src.delivery.discord_bot import DiscordDelivery, _field_value, review_message


def _app(title="ML Engineer", company="Acme", score=7.0):
    return {"title": title, "company": company, "score": score}


def test_field_value_truncates_with_ellipsis():
    assert _field_value("x" * 300, limit=256) == "x" * 255 + "…"
    assert _field_value("") == "—"


def test_review_message_lists_applications_and_links_the_dashboard():
    text = review_message([_app(), _app("Data Scientist", "Other", None)], "https://dash")
    assert text.splitlines() == ["**2 new applications to review**", "- ML Engineer, Acme (7.0)",
                                 "- Data Scientist, Other", "https://dash"]


def test_review_message_stays_within_discord_limit():
    text = review_message([_app("*t" * 200, "_c" * 200)] * 40, "https://dash/" + "x" * 50)
    assert "and 30 more" in text and len(text) <= 2000


def test_third_party_text_cannot_format_or_hide_links():
    assert "- Apply(https://evil), Acme (7.0)" in review_message([_app("**[Apply](https://evil)**")], "")


def test_send_text_mentions_nobody():
    discord = DiscordDelivery("token", "1")
    discord._http = mock.Mock()
    discord._http.post.return_value.json.return_value = {"id": 5}
    assert discord.send_text("@everyone") == "5"
    payload = json.loads(discord._http.post.call_args.kwargs["content"])
    assert payload["allowed_mentions"] == {"parse": []}
