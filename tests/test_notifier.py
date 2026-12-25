"""Unit tests for scrape failure handling, truncation guards, and id migration."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import requests

import main
import scraper

REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_SEEN_EVENTS = REPO_ROOT / "data" / "seen_events.json"
REAL_LAST_RUN = REPO_ROOT / "data" / "last_run.txt"


def _file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


REAL_SEEN_DIGEST = _file_digest(REAL_SEEN_EVENTS)
REAL_LAST_RUN_DIGEST = _file_digest(REAL_LAST_RUN)


class FakeResponse:
    def __init__(
        self,
        *,
        status_code: int = 200,
        payload: Any = None,
        text: str = "",
        json_error: Exception | None = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self._json_error = json_error

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error", response=self)

    def json(self) -> Any:
        if self._json_error is not None:
            raise self._json_error
        if self._payload is None and self.text:
            return json.loads(self.text)
        return self._payload


def _release_row(release_id: str, waterbody: str = "LAFARGE") -> dict[str, Any]:
    return {
        "id": release_id,
        "date": "2026-06-14",
        "water": waterbody,
        "town": "Coquitlam",
        "species": "Rainbow Trout",
        "strain": "Fraser Valley",
        "ploidy": "3N",
        "stage": "Catchable",
        "sizeG": 250,
        "qty": 500,
    }


def _event(release_id: str, waterbody: str = "LAFARGE") -> dict[str, Any]:
    return {
        "id": release_id,
        "date": "2026-06-14",
        "waterbody": waterbody,
        "town": "Coquitlam",
        "species": "Rainbow Trout",
        "strain": "Fraser Valley",
        "genotype": "3N",
        "life_stage": "Catchable",
        "avg_size_g": "250",
        "quantity": "500",
    }


def _complete_payload(rows: list[dict[str, Any]], **overrides: Any) -> dict[str, Any]:
    payload = {
        "rows": rows,
        "total": len(rows),
        "incomplete": [],
        "page": 1,
    }
    payload.update(overrides)
    return payload


class RepoDataGuardMixin:
    def tearDown(self) -> None:
        self.assertEqual(
            _file_digest(REAL_SEEN_EVENTS),
            REAL_SEEN_DIGEST,
            "tests mutated the real data/seen_events.json",
        )
        self.assertEqual(
            _file_digest(REAL_LAST_RUN),
            REAL_LAST_RUN_DIGEST,
            "tests mutated the real data/last_run.txt",
        )


class ScraperPayloadTests(RepoDataGuardMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.sleep_patcher = patch("scraper.time.sleep")
        self.sleep_patcher.start()
        self.addCleanup(self.sleep_patcher.stop)

    def _session_with_json_sequence(self, json_responses: list[FakeResponse]) -> MagicMock:
        session = MagicMock()
        html = FakeResponse(text="<html></html>")
        remaining = list(json_responses)

        def fake_get(url: str, **kwargs: Any) -> FakeResponse:
            if url == scraper.STOCKING_PAGE_URL:
                return html
            if url == scraper.RELEASES_URL:
                if not remaining:
                    raise AssertionError("unexpected extra releases request")
                return remaining.pop(0)
            raise AssertionError(f"unexpected URL {url}")

        session.get.side_effect = fake_get
        session._remaining = remaining  # type: ignore[attr-defined]
        return session

    def test_retries_json_decode_errors_then_succeeds(self) -> None:
        decode_error = requests.exceptions.JSONDecodeError("Expecting value", "not-json", 0)
        session = self._session_with_json_sequence(
            [
                FakeResponse(json_error=decode_error),
                FakeResponse(json_error=ValueError("No JSON object could be decoded")),
                FakeResponse(payload=_complete_payload([_release_row("100371")])),
            ]
        )

        events = scraper.fetch_releases(session=session, end="2026-12-25")

        self.assertEqual([event["id"] for event in events], ["100371"])
        releases_calls = [
            call for call in session.get.call_args_list if call.args[0] == scraper.RELEASES_URL
        ]
        self.assertEqual(len(releases_calls), 3)
        self.assertEqual(scraper.time.sleep.call_count, 2)

    def test_json_decode_error_raises_after_retries(self) -> None:
        decode_error = requests.exceptions.JSONDecodeError("Expecting value", "<html>", 0)
        session = self._session_with_json_sequence(
            [FakeResponse(json_error=decode_error) for _ in range(scraper.MAX_ATTEMPTS)]
        )

        with self.assertRaises(requests.exceptions.JSONDecodeError):
            scraper.fetch_releases(session=session, end="2026-12-25")

        releases_calls = [
            call for call in session.get.call_args_list if call.args[0] == scraper.RELEASES_URL
        ]
        self.assertEqual(len(releases_calls), scraper.MAX_ATTEMPTS)

    def test_malformed_payload_missing_rows_raises(self) -> None:
        session = self._session_with_json_sequence(
            [FakeResponse(payload={"total": 2, "incomplete": []})]
        )
        with self.assertRaises(scraper.ReleasesPayloadError):
            scraper.fetch_releases(session=session, end="2026-12-25")

    def test_malformed_payload_non_list_rows_raises(self) -> None:
        session = self._session_with_json_sequence(
            [FakeResponse(payload={"rows": {"id": "1"}, "total": 1, "incomplete": []})]
        )
        with self.assertRaises(scraper.ReleasesPayloadError):
            scraper.fetch_releases(session=session, end="2026-12-25")

    def test_malformed_payload_non_object_raises(self) -> None:
        session = self._session_with_json_sequence([FakeResponse(payload=["not", "a", "dict"])])
        with self.assertRaises(scraper.ReleasesPayloadError):
            scraper.fetch_releases(session=session, end="2026-12-25")

    def test_truncated_when_rows_fewer_than_total(self) -> None:
        session = self._session_with_json_sequence(
            [
                FakeResponse(
                    payload=_complete_payload(
                        [_release_row("1"), _release_row("2")],
                        total=10,
                    )
                )
            ]
        )
        with self.assertRaises(scraper.ReleasesPayloadError) as ctx:
            scraper.fetch_releases(session=session, end="2026-12-25")
        self.assertIn("Truncated", str(ctx.exception))

    def test_truncated_when_incomplete_is_non_empty(self) -> None:
        session = self._session_with_json_sequence(
            [
                FakeResponse(
                    payload=_complete_payload(
                        [_release_row("1")],
                        incomplete=["region-2"],
                    )
                )
            ]
        )
        with self.assertRaises(scraper.ReleasesPayloadError) as ctx:
            scraper.fetch_releases(session=session, end="2026-12-25")
        self.assertIn("incomplete", str(ctx.exception).lower())

    def test_http_error_is_retried_then_raised(self) -> None:
        session = MagicMock()
        html = FakeResponse(text="<html></html>")
        session.get.side_effect = [
            html,
            FakeResponse(status_code=503),
            FakeResponse(status_code=503),
            FakeResponse(status_code=503),
        ]

        with self.assertRaises(requests.HTTPError):
            scraper.fetch_releases(session=session, end="2026-12-25")

        releases_calls = [
            call for call in session.get.call_args_list if call.args[0] == scraper.RELEASES_URL
        ]
        self.assertEqual(len(releases_calls), scraper.MAX_ATTEMPTS)


class MainFailureAndMigrationTests(RepoDataGuardMixin, unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        data_dir = Path(self.tmpdir.name)
        self.seen_file = data_dir / "seen_events.json"
        self.heartbeat_file = data_dir / "last_run.txt"
        self.original_seen = {"seen_event_ids": ["100", "101"]}
        self.original_heartbeat = "Last run (UTC): 2026-01-01T00:00:00Z\n"
        self.seen_file.write_text(json.dumps(self.original_seen, indent=2) + "\n", encoding="utf-8")
        self.heartbeat_file.write_text(self.original_heartbeat, encoding="utf-8")

        self.data_patch = patch.object(main, "DATA_FILE", self.seen_file)
        self.heartbeat_patch = patch.object(main, "HEARTBEAT_FILE", self.heartbeat_file)
        self.dotenv_patch = patch.object(main, "load_dotenv")
        self.data_patch.start()
        self.heartbeat_patch.start()
        self.dotenv_patch.start()
        self.addCleanup(self.data_patch.stop)
        self.addCleanup(self.heartbeat_patch.stop)
        self.addCleanup(self.dotenv_patch.stop)

        self.env_patch = patch.dict(
            os.environ,
            {"TELEGRAM_BOT_TOKEN": "token", "TELEGRAM_CHAT_ID": "123"},
            clear=False,
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def _assert_state_untouched(self) -> None:
        self.assertEqual(
            json.loads(self.seen_file.read_text(encoding="utf-8")),
            self.original_seen,
        )
        self.assertEqual(self.heartbeat_file.read_text(encoding="utf-8"), self.original_heartbeat)

    def test_fetch_error_exits_nonzero_without_mutating_state(self) -> None:
        with patch.object(
            main.scraper,
            "scrape_stocking_events",
            side_effect=requests.ConnectionError("network down"),
        ):
            exit_code = main.main()

        self.assertNotEqual(exit_code, 0)
        self._assert_state_untouched()

    def test_json_decode_error_exits_nonzero_without_mutating_state(self) -> None:
        decode_error = requests.exceptions.JSONDecodeError("Expecting value", "nope", 0)
        with patch.object(main.scraper, "scrape_stocking_events", side_effect=decode_error):
            exit_code = main.main()

        self.assertNotEqual(exit_code, 0)
        self._assert_state_untouched()

    def test_malformed_payload_exits_nonzero_without_mutating_state(self) -> None:
        with patch.object(
            main.scraper,
            "scrape_stocking_events",
            side_effect=scraper.ReleasesPayloadError("missing rows"),
        ):
            exit_code = main.main()

        self.assertNotEqual(exit_code, 0)
        self._assert_state_untouched()

    def test_zero_rows_exits_nonzero_without_mutating_state(self) -> None:
        with patch.object(main.scraper, "scrape_stocking_events", return_value=[]):
            exit_code = main.main()

        self.assertNotEqual(exit_code, 0)
        self._assert_state_untouched()

    def test_truncation_error_exits_nonzero_without_mutating_state(self) -> None:
        with patch.object(
            main.scraper,
            "scrape_stocking_events",
            side_effect=scraper.ReleasesPayloadError("Truncated releases payload"),
        ):
            exit_code = main.main()

        self.assertNotEqual(exit_code, 0)
        self._assert_state_untouched()

    def test_legacy_sha1_ids_trigger_migration_reseed(self) -> None:
        legacy_ids = ["abcdef0123456789", "0123456789abcdef"]
        self.seen_file.write_text(
            json.dumps({"seen_event_ids": legacy_ids}, indent=2) + "\n",
            encoding="utf-8",
        )
        events = [_event("200"), _event("201")]

        with patch.object(main.scraper, "scrape_stocking_events", return_value=events), patch.object(
            main.notifier, "send_telegram_message"
        ) as send_mock:
            exit_code = main.main()

        self.assertEqual(exit_code, 0)
        send_mock.assert_not_called()
        saved = json.loads(self.seen_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["seen_event_ids"], ["200", "201"])

    def test_disjoint_numeric_ids_do_not_reseed_and_still_notify(self) -> None:
        events = [_event("200"), _event("201")]

        with patch.object(main.scraper, "scrape_stocking_events", return_value=events), patch.object(
            main.notifier, "send_telegram_message", return_value=True
        ) as send_mock:
            exit_code = main.main()

        self.assertEqual(exit_code, 0)
        send_mock.assert_called_once()
        message = send_mock.call_args.args[2]
        self.assertIn("LAFARGE", message.upper())
        saved = json.loads(self.seen_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["seen_event_ids"], ["100", "101", "200", "201"])

    def test_end_to_end_json_retries_are_used_by_main(self) -> None:
        decode_error = requests.exceptions.JSONDecodeError("Expecting value", "bad", 0)
        html = FakeResponse(text="<html></html>")
        responses = [
            html,
            FakeResponse(json_error=decode_error),
            FakeResponse(json_error=decode_error),
            FakeResponse(json_error=decode_error),
        ]

        with patch("scraper.time.sleep"), patch("scraper.requests.Session") as session_cls:
            session = MagicMock()
            session.get.side_effect = responses
            session_cls.return_value = session
            exit_code = main.main()

        self.assertNotEqual(exit_code, 0)
        self._assert_state_untouched()
        releases_calls = [
            call for call in session.get.call_args_list if call.args[0] == scraper.RELEASES_URL
        ]
        self.assertEqual(len(releases_calls), scraper.MAX_ATTEMPTS)


if __name__ == "__main__":
    unittest.main()
