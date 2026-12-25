"""Fetch and parse the GoFishBC stocking report.

The public stocking page at https://www.gofishbc.com/stocked-fish/ is a
JavaScript app. It loads release data from the WordPress REST API:

    GET /wp-json/ffsbc-stocking/v1/releases

A plain HTTP GET with a browser User-Agent is enough; no headless browser is
required. Region 2 is the Lower Mainland.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

import requests

logger = logging.getLogger(__name__)

STOCKING_PAGE_URL = "https://www.gofishbc.com/stocked-fish/"
RELEASES_URL = "https://www.gofishbc.com/wp-json/ffsbc-stocking/v1/releases"
DEFAULT_REGION = "2"
HISTORY_START = "1990-01-01"

# A realistic browser User-Agent. Some WAFs reject the default requests UA.
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)

MAX_ATTEMPTS = 3
BACKOFF_BASE_SECONDS = 2
REQUEST_TIMEOUT_SECONDS = 30

# JSON decode failures are transient (truncated bodies, HTML error pages) and
# should be retried with the same backoff as HTTP/network errors.
_RETRYABLE_ERRORS = (requests.RequestException, ValueError)


class ReleasesPayloadError(ValueError):
    """Raised when the releases API returns a malformed or truncated payload."""


def _headers(*, accept: str) -> dict[str, str]:
    return {
        "User-Agent": USER_AGENT,
        "Accept": accept,
        "Referer": STOCKING_PAGE_URL,
    }


def _sleep_before_retry(attempt: int) -> None:
    sleep_for = BACKOFF_BASE_SECONDS ** attempt
    logger.info("Retrying in %ds...", sleep_for)
    time.sleep(sleep_for)


def _get_with_retries(
    session: requests.Session,
    url: str,
    *,
    params: dict[str, str] | None = None,
    accept: str,
) -> requests.Response:
    last_error: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            logger.info("GET %s (attempt %d/%d)", url, attempt, MAX_ATTEMPTS)
            resp = session.get(
                url,
                params=params,
                headers=_headers(accept=accept),
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            resp.raise_for_status()
            return resp
        except requests.RequestException as exc:
            last_error = exc
            logger.warning("Fetch attempt %d failed: %s", attempt, exc)
            if attempt < MAX_ATTEMPTS:
                _sleep_before_retry(attempt)

    raise last_error if last_error else RuntimeError(f"Failed to fetch {url}")


def _get_json_with_retries(
    session: requests.Session,
    url: str,
    *,
    params: dict[str, str] | None = None,
    accept: str,
) -> Any:
    """GET a URL and parse JSON, retrying HTTP, network, and decode errors."""
    last_error: Exception | None = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            logger.info("GET %s (attempt %d/%d)", url, attempt, MAX_ATTEMPTS)
            resp = session.get(
                url,
                params=params,
                headers=_headers(accept=accept),
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
            resp.raise_for_status()
            return resp.json()
        except _RETRYABLE_ERRORS as exc:
            last_error = exc
            logger.warning("Fetch attempt %d failed: %s", attempt, exc)
            if attempt < MAX_ATTEMPTS:
                _sleep_before_retry(attempt)

    raise last_error if last_error else RuntimeError(f"Failed to fetch {url}")


def _normalize_release(row: dict[str, Any]) -> dict[str, Any] | None:
    """Map one API release onto the event dict used by the rest of the bot."""
    release_id = row.get("id")
    if release_id is None:
        return None

    quantity = row.get("qty", "")
    size = row.get("sizeG", "")
    return {
        "id": str(release_id),
        "date": str(row.get("date") or ""),
        "waterbody": str(row.get("water") or ""),
        "town": str(row.get("town") or ""),
        "species": str(row.get("species") or ""),
        "strain": str(row.get("strain") or ""),
        "genotype": str(row.get("ploidy") or ""),
        "life_stage": str(row.get("stage") or ""),
        "avg_size_g": "" if size in (None, "") else str(size),
        "quantity": "" if quantity in (None, "") else str(quantity),
    }


def _incomplete_is_set(incomplete: Any) -> bool:
    """Return True when the API marks the payload as incomplete."""
    if incomplete is None or incomplete is False:
        return False
    if incomplete in ("", 0, [], {}):
        return False
    return bool(incomplete)


def _validate_releases_payload(payload: Any) -> list[Any]:
    """Return ``rows`` from a complete releases payload, or raise."""
    if not isinstance(payload, dict):
        raise ReleasesPayloadError(
            f"Releases payload is not a JSON object (got {type(payload).__name__})."
        )

    rows = payload.get("rows")
    if not isinstance(rows, list):
        raise ReleasesPayloadError("Releases payload is missing a list 'rows' field.")

    incomplete = payload.get("incomplete")
    if _incomplete_is_set(incomplete):
        raise ReleasesPayloadError(
            f"Releases payload is incomplete: {incomplete!r}."
        )

    if "total" in payload and payload.get("total") is not None:
        try:
            total = int(payload["total"])
        except (TypeError, ValueError) as exc:
            raise ReleasesPayloadError(
                f"Releases payload has a non-integer total: {payload.get('total')!r}."
            ) from exc
        if len(rows) < total:
            raise ReleasesPayloadError(
                f"Truncated releases payload: got {len(rows)} rows but total is {total}."
            )

    return rows


def fetch_releases(
    region: str = DEFAULT_REGION,
    *,
    session: requests.Session | None = None,
    start: str = HISTORY_START,
    end: str | None = None,
) -> list[dict[str, Any]]:
    """Fetch stocking releases for a region from the GoFishBC REST API."""
    sess = session or requests.Session()
    end_date = end or datetime.now(timezone.utc).date().isoformat()

    # Visit the public report page first so Cloudflare/session cookies are set.
    _get_with_retries(sess, STOCKING_PAGE_URL, accept="text/html,application/xhtml+xml")

    params = {
        "start": start,
        "end": end_date,
        "region[]": region,
        "sort": "date",
        "dir": "desc",
        "page": "1",
        "per_page": "all",
    }
    payload = _get_json_with_retries(
        sess,
        RELEASES_URL,
        params=params,
        accept="application/json",
    )
    rows = _validate_releases_payload(payload)

    events: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        event = _normalize_release(row)
        if event is not None:
            events.append(event)

    logger.info("Fetched %d stocking events from GoFishBC API.", len(events))
    return events


def scrape_stocking_events(region: str = DEFAULT_REGION) -> list[dict[str, Any]]:
    """High-level helper: fetch stocking events for a region."""
    return fetch_releases(region)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sample = scrape_stocking_events()
    print(f"Found {len(sample)} events. First few:")
    for item in sample[:5]:
        print(item)
