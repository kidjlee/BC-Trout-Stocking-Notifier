"""Entry point: scrape GoFishBC, detect new stockings, notify via Telegram.

Run by GitHub Actions on a daily schedule. Scrape, decode, payload, and empty
report failures exit non-zero and leave persisted state files unchanged.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

import notifier
import scraper

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("fish-notifier")

DATA_FILE = Path(__file__).parent / "data" / "seen_events.json"
HEARTBEAT_FILE = Path(__file__).parent / "data" / "last_run.txt"
REGION = scraper.DEFAULT_REGION
LEGACY_SHA1_ID = re.compile(r"^[0-9a-f]{16}$")


def write_heartbeat() -> None:
    """Record the time of this run.

    Committing this file daily keeps the repository "active" so GitHub never
    auto-disables the scheduled workflow (which happens after 60 days of no
    repository activity), guaranteeing the bot keeps running year-round.
    """
    HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    HEARTBEAT_FILE.write_text(f"Last run (UTC): {stamp}\n", encoding="utf-8")


def load_seen_ids() -> tuple[set[str], bool]:
    """Load previously seen event ids.

    Returns ``(seen_ids, is_first_run)``. ``is_first_run`` is True when the
    state file is missing or empty, which suppresses the initial notification
    flood (the historical table contains hundreds of past events).
    """
    if not DATA_FILE.exists():
        logger.info("No state file at %s -- treating this as the first run.", DATA_FILE)
        return set(), True

    try:
        data = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        seen = set(data.get("seen_event_ids", []))
        is_first_run = len(seen) == 0
        logger.info("Loaded %d previously seen event ids.", len(seen))
        return seen, is_first_run
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("Could not read state file (%s); treating as first run.", exc)
        return set(), True


def save_seen_ids(seen_ids: set[str]) -> None:
    """Persist the set of seen event ids back to the JSON state file."""
    DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {"seen_event_ids": sorted(seen_ids)}
    DATA_FILE.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    logger.info("Saved %d seen event ids to %s.", len(seen_ids), DATA_FILE)


def stored_ids_are_legacy_sha1(seen_ids: set[str]) -> bool:
    """Return True when every stored id is a legacy 16-char hex SHA-1."""
    return bool(seen_ids) and all(LEGACY_SHA1_ID.fullmatch(event_id) for event_id in seen_ids)


def main() -> int:
    load_dotenv()

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "")

    try:
        events: list[dict[str, Any]] = scraper.scrape_stocking_events(REGION)
    except Exception as exc:  # noqa: BLE001 - surface scrape/payload failures to the workflow
        logger.error("Scrape failed, exiting without changes: %s", exc)
        return 1

    if not events:
        logger.error("No events parsed (possible site change or empty report); nothing to do.")
        return 1

    write_heartbeat()

    seen_ids, is_first_run = load_seen_ids()
    current_ids = {event["id"] for event in events}

    if is_first_run:
        logger.info("First run: seeding state with %d events, no notification sent.", len(current_ids))
        save_seen_ids(current_ids)
        return 0

    # Re-seed only when migrating off the legacy HTML-table SHA-1 ids. A
    # disjoint numeric API response is treated as genuinely new events.
    if seen_ids.isdisjoint(current_ids) and stored_ids_are_legacy_sha1(seen_ids):
        logger.warning(
            "Stored ids are legacy 16-char SHA-1 hashes with no overlap against "
            "the current report; re-seeding %d events without sending a notification.",
            len(current_ids),
        )
        save_seen_ids(current_ids)
        return 0

    new_events = [event for event in events if event["id"] not in seen_ids]

    if not new_events:
        logger.info("No new stocking events. Silent run.")
        return 0

    logger.info("Found %d new stocking event(s).", len(new_events))
    message = notifier.format_message(new_events)
    print(message)

    if not (token and chat_id):
        logger.error("Telegram secrets not configured; cannot notify.")
        logger.warning("Leaving state unchanged so events aren't lost.")
        return 0

    sent = notifier.send_telegram_message(token, chat_id, message)

    if sent:
        save_seen_ids(seen_ids | current_ids)
    else:
        # Don't mark events as seen if the notification failed, so we retry next run.
        logger.warning("Notification not sent; leaving state unchanged to retry next run.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
