"""Google Chat messages through an incoming webhook."""

import json
import logging
import urllib.request

from runner import config

log = logging.getLogger(__name__)


def send(settings: dict[str, str], text: str) -> bool:
    """Post a message. Never raises, and never logs the URL: it holds the key."""
    url = settings.get(config.CHAT_WEBHOOK)
    if not url:
        log.warning("Chat message not sent: %s is not set", config.CHAT_WEBHOOK)
        return False
    if not url.startswith("https://chat.googleapis.com/"):
        log.error("Chat message not sent: %s is not a Google Chat URL", config.CHAT_WEBHOOK)
        return False
    request = urllib.request.Request(
        url,
        data=json.dumps({"text": text[:4000]}).encode("utf-8"),
        headers={"Content-Type": "application/json; charset=UTF-8"},
    )
    try:
        with urllib.request.urlopen(request, timeout=20):
            return True
    except Exception as exc:
        log.error("Chat message failed: %s", type(exc).__name__)
        return False
