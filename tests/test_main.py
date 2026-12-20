import json
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, call, patch

import requests
from icalendar import Calendar

from main import HolidayManager


class HolidayManagerTest(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(temp_dir.name)

        env = patch.dict(os.environ, {"HOLIDAY_API_KEY": "test-key"})
        env.start()
        self.addCleanup(env.stop)

        # Keep tests independent of the machine's year and New Year's midnight.
        clock = patch("main.datetime", wraps=datetime)
        self.addCleanup(clock.stop)
        clock.start().now.return_value = datetime(2026, 12, 18)
        self.year = 2026
        self.manager = HolidayManager()

    def make_response(self, year, status=200):
        response = Mock()
        response.status_code = status
        response.json.return_value = {
            "response": {
                "header": {"resultCode": "00"},
                "body": {
                    "totalCount": 1,
                    "items": {
                        "item": [
                            {
                                "locdate": year * 10000 + 101,
                                "dateName": "1월1일",
                            }
                        ]
                    },
                },
            }
        }
        return response

    @patch("main.time.sleep")
    @patch("main.requests.get")
    def test_timeout_then_success(self, get, sleep):
        get.side_effect = [
            requests.exceptions.ConnectTimeout(),
            requests.exceptions.ReadTimeout(),
            self.make_response(self.year),
        ]

        self.assertEqual(len(self.manager.fetch_holiday_list(self.year)), 1)
        self.assertEqual(get.call_count, 3)
        self.assertEqual(sleep.call_args_list, [call(1), call(2)])
        for request in get.call_args_list:
            self.assertTrue(request.args[0].startswith("https://"))
            self.assertEqual(request.kwargs["timeout"], (5, 15))
            self.assertFalse(request.kwargs["allow_redirects"])

    @patch("main.time.sleep")
    @patch("main.requests.get")
    def test_retry_exhausted(self, get, sleep):
        get.side_effect = requests.exceptions.ConnectTimeout("test-key")
        with self.assertRaisesRegex(RuntimeError, "4 attempts") as error:
            self.manager.fetch_holiday_list(self.year)

        self.assertNotIn("test-key", str(error.exception))
        self.assertEqual(get.call_count, 4)
        self.assertEqual(sleep.call_args_list, [call(1), call(2), call(4)])

    @patch("main.time.sleep")
    @patch("main.requests.get")
    def test_retryable_http_status(self, get, sleep):
        get.side_effect = [
            self.make_response(self.year, status=503),
            self.make_response(self.year, status=429),
            self.make_response(self.year),
        ]

        self.manager.fetch_holiday_list(self.year)

        self.assertEqual(get.call_count, 3)
        self.assertEqual(sleep.call_args_list, [call(1), call(2)])

    @patch("main.time.sleep")
    @patch("main.requests.get")
    def test_permanent_http_error_not_retried(self, get, sleep):
        for status in (301, 401, 403, 404):
            with self.subTest(status=status):
                get.reset_mock()
                get.return_value = self.make_response(self.year, status=status)
                with self.assertRaisesRegex(RuntimeError, f"HTTP {status}"):
                    self.manager.fetch_holiday_list(self.year)
                get.assert_called_once()
        sleep.assert_not_called()

    @patch("main.time.sleep")
    @patch("main.requests.get")
    def test_tls_error_not_retried(self, get, sleep):
        get.side_effect = requests.exceptions.SSLError("test-key")
        with self.assertRaisesRegex(RuntimeError, "TLS") as error:
            self.manager.fetch_holiday_list(self.year)
        self.assertNotIn("test-key", str(error.exception))
        get.assert_called_once()
        sleep.assert_not_called()

    @patch("main.requests.get")
    def test_missing_api_key(self, get):
        with patch.dict(os.environ, {"HOLIDAY_API_KEY": ""}):
            with self.assertRaisesRegex(RuntimeError, "HOLIDAY_API_KEY"):
                self.manager.fetch_holiday_list(self.year)
        get.assert_not_called()

    @patch("main.requests.get")
    def test_invalid_api_result(self, get):
        response = self.make_response(self.year)
        response.json.return_value["response"]["header"]["resultCode"] = "30"
        get.return_value = response
        with self.assertRaises(RuntimeError):
            self.manager.fetch_holiday_list(self.year)
        get.assert_called_once()

    @patch("main.requests.get")
    def test_incomplete_response(self, get):
        response = self.make_response(self.year)
        response.json.return_value["response"]["body"]["totalCount"] = 20
        get.return_value = response
        with self.assertRaises(RuntimeError):
            self.manager.fetch_holiday_list(self.year)

    @patch("main.requests.get")
    def test_single_item_response(self, get):
        response = self.make_response(self.year)
        items = response.json.return_value["response"]["body"]["items"]
        items["item"] = items["item"][0]
        get.return_value = response

        result = self.manager.fetch_holiday_list(self.year)
        self.assertIsInstance(result, list)
        self.assertEqual(len(result), 1)

    @patch("main.requests.get")
    def test_empty_response(self, get):
        response = self.make_response(self.year)
        body = response.json.return_value["response"]["body"]
        body["totalCount"] = 0
        body["items"] = ""
        get.return_value = response
        with self.assertRaises(RuntimeError):
            self.manager.fetch_holiday_list(self.year)

    @patch("main.requests.get")
    def test_invalid_dates(self, get):
        for date in (202611, 20260230, 20270101):
            with self.subTest(date=date):
                response = self.make_response(self.year)
                response.json.return_value["response"]["body"]["items"]["item"][0][
                    "locdate"
                ] = date
                get.return_value = response
                with self.assertRaises(RuntimeError):
                    self.manager.fetch_holiday_list(self.year)

    @patch("main.time.sleep")
    @patch("main.requests.get")
    def test_preserve_files_on_second_year_failure(self, get, sleep):
        files = {
            Path("data/2023.json"): b"{}",
            Path("data/2026.json"): json.dumps(
                {"2026-01-01": ["기존 명칭"]}
            ).encode(),
            Path("data/2027.json"): json.dumps(
                {"2027-01-01": ["1월1일"]}
            ).encode(),
            Path("holidays.ics"): b"existing calendar",
        }
        for file, content in files.items():
            file.write_bytes(content)

        get.side_effect = [
            self.make_response(self.year),
            *[requests.exceptions.ConnectTimeout() for _ in range(4)],
        ]
        with self.assertRaises(RuntimeError):
            self.manager.process_holidays()

        for file, content in files.items():
            self.assertEqual(file.read_bytes(), content)

    @patch("main.requests.get")
    def test_prevent_holiday_removal(self, get):
        current = Path("data/2026.json")
        current.write_text(
            json.dumps(
                {"2026-01-01": ["1월1일"], "2026-12-25": ["기독탄신일"]}
            ),
            encoding="utf-8",
        )
        before = current.read_bytes()
        get.return_value = self.make_response(self.year)

        with self.assertRaisesRegex(RuntimeError, "Unexpected holiday removal"):
            self.manager.process_holidays()

        self.assertEqual(current.read_bytes(), before)

    @patch("main.requests.get")
    def test_successful_update_and_idempotency(self, get):
        get.side_effect = [
            self.make_response(self.year),
            self.make_response(self.year + 1),
            self.make_response(self.year),
            self.make_response(self.year + 1),
        ]

        self.assertTrue(self.manager.process_holidays())
        ics = Path("holidays.ics")
        before = ics.read_bytes()
        events = Calendar.from_ical(before).walk("VEVENT")
        self.assertEqual(
            {event.decoded("DTSTART").isoformat() for event in events},
            {"2026-01-01", "2027-01-01"},
        )
        self.assertFalse(self.manager.process_holidays())
        self.assertEqual(ics.read_bytes(), before)

    @patch("main.requests.get")
    def test_cleanup_regenerates_ics(self, get):
        get.side_effect = [
            self.make_response(self.year),
            self.make_response(self.year + 1),
            self.make_response(self.year),
            self.make_response(self.year + 1),
        ]
        old_file = Path("data/2024.json")
        old_file.write_text('{"2024-01-01": ["1월1일"]}', encoding="utf-8")

        self.manager.process_holidays()
        self.assertTrue(old_file.exists())
        ics = Path("holidays.ics")
        self.assertIn(b"20240101", ics.read_bytes())

        # Simulate the next calendar year without changing holiday data.
        with patch("main.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2027, 1, 1)
            get.side_effect = [
                self.make_response(2027),
                self.make_response(2028),
            ]
            # Pre-seed next year's data so cleanup is the only change.
            self.manager.save_json({"2028-01-01": ["1월1일"]}, 2028)
            self.assertTrue(self.manager.process_holidays())

        self.assertFalse(old_file.exists())
        self.assertNotIn(b"20240101", ics.read_bytes())


if __name__ == "__main__":
    unittest.main()
