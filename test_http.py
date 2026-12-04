"""HTTP and inventory regression tests. All responses are local fixtures."""

import importlib.util
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
import sys
import unittest
import urllib.error
from unittest.mock import MagicMock, patch

import tracker


class HttpTests(unittest.TestCase):
    url = "https://example.invalid/inventory"

    def http_error(self, status, headers=None):
        return urllib.error.HTTPError(self.url, status, "test response", headers or {}, None)

    def test_403_and_429_are_never_immediately_retried(self):
        for status in (403, 429):
            with self.subTest(status=status), patch.object(
                tracker.urllib.request, "urlopen", side_effect=self.http_error(status)
            ) as request, patch.object(tracker.time, "sleep") as sleep:
                with self.assertRaises(urllib.error.HTTPError):
                    tracker.request_raw(self.url, headers={}, transient_retries=3)
                request.assert_called_once()
                sleep.assert_not_called()

    def test_transient_http_retries_are_bounded(self):
        for status in (500, 502, 503, 504):
            with self.subTest(status=status), patch.object(
                tracker.urllib.request, "urlopen", side_effect=self.http_error(status)
            ) as request, patch.object(tracker.time, "sleep") as sleep:
                with self.assertRaises(urllib.error.HTTPError):
                    tracker.request_raw(self.url, headers={}, transient_retries=1)
                self.assertEqual(request.call_count, 2)
                sleep.assert_called_once()

    def test_transient_error_can_recover_once(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.read.return_value = b'{"success":true}'
        response.headers = {"Content-Type": "application/json"}
        with patch.object(tracker.urllib.request, "urlopen", side_effect=[
            self.http_error(503), response
        ]) as request, patch.object(tracker.time, "sleep") as sleep:
            result = tracker.request_raw(self.url, headers={})
        self.assertEqual(result, (200, b'{"success":true}', {"content-type": "application/json"}))
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once()

    def test_403_after_transient_error_stops_retries(self):
        with patch.object(tracker.urllib.request, "urlopen", side_effect=[
            self.http_error(503), self.http_error(403)
        ]) as request, patch.object(tracker.time, "sleep") as sleep:
            with self.assertRaises(urllib.error.HTTPError) as result:
                tracker.request_raw(self.url, headers={}, transient_retries=3)
        self.assertEqual(result.exception.code, 403)
        self.assertEqual(request.call_count, 2)
        sleep.assert_called_once()

    def test_retry_after_seconds_and_invalid_values(self):
        for headers, expected in (
            ({"Retry-After": "3600"}, 3600),
            ({"retry-after": "1200"}, 1200),
            ({"Retry-After": "1"}, 300),
            ({"Retry-After": "invalid"}, 300),
            ({}, 300),
        ):
            with self.subTest(headers=headers):
                self.assertEqual(tracker.retry_after_seconds(headers, 300), expected)

    def test_retry_after_http_date_rounds_up(self):
        current = datetime(2026, 11, 15, 12, 0, 0, 500000, tzinfo=timezone.utc)
        future = current + timedelta(seconds=3600, microseconds=500000)
        headers = {"Retry-After": format_datetime(future, usegmt=True)}
        with patch.object(tracker, "now", return_value=current):
            self.assertEqual(tracker.retry_after_seconds(headers, 300), 3601)
            past = {"Retry-After": format_datetime(current - timedelta(hours=1), usegmt=True)}
            self.assertEqual(tracker.retry_after_seconds(past, 300), 300)

    def test_inventory_http_error_preserves_server_wait(self):
        with patch.object(tracker, "request_json", side_effect=self.http_error(429, {"Retry-After": "3600"})):
            state, info = tracker.check_inventory("LCFEGF50LD90")
        self.assertEqual(state, "error")
        self.assertEqual(info["http_status"], 429)
        self.assertEqual(info["retry_after"], 3600)


class InventoryTests(unittest.TestCase):
    def check(self, payload):
        with patch.object(tracker, "request_json", return_value=payload):
            return tracker.check_inventory("LCFEGF50LD90")

    def test_observed_nvidia_false_string_is_out_of_stock(self):
        state, _ = self.check({"success": True, "map": None, "listMap": [{
            "is_active": "false", "product_url": "", "price": "2099",
            "fe_sku": "LCFEGF50LD90_ES", "locale": "ES",
        }]})
        self.assertEqual(state, "out_of_stock")

    def test_positive_stock_signals(self):
        for positive in ({"is_active": "true"}, {"isAvailable": True}, {"stock": "2"}):
            with self.subTest(positive=positive):
                state, info = self.check({"success": True, "listMap": [positive]})
                self.assertEqual(state, "in_stock")
                self.assertEqual(info["sku"], "LCFEGF50LD90")

    def test_malformed_and_empty_responses_are_distinct(self):
        for payload in ([], {"success": False}, {"listMap": None}, {"listMap": "invalid"}):
            with self.subTest(payload=payload):
                self.assertEqual(self.check(payload)[0], "error")
        self.assertEqual(self.check({"success": True, "listMap": []})[0], "empty")


class StrictPurchaseGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # adaptive_runner installs replacements on its imported tracker. Use an
        # isolated module so importing these tests never changes other suites.
        root = Path(__file__).resolve().parent
        tracker_spec = importlib.util.spec_from_file_location("isolated_tracker", root / "tracker.py")
        isolated_tracker = importlib.util.module_from_spec(tracker_spec)
        tracker_spec.loader.exec_module(isolated_tracker)
        runner_spec = importlib.util.spec_from_file_location("isolated_runner", root / "adaptive_runner.py")
        cls.runner = importlib.util.module_from_spec(runner_spec)
        with patch.dict(sys.modules, {"tracker": isolated_tracker}):
            runner_spec.loader.exec_module(cls.runner)

    def test_positive_signal_requires_http_purchase_url(self):
        for url, expected in (("", "out_of_stock"), ("javascript:alert(1)", "out_of_stock"),
                              ("https://", "out_of_stock"), ("https://[", "out_of_stock"),
                              ("https://store.example.invalid/buy", "in_stock")):
            with self.subTest(url=url), patch.object(self.runner, "_original_check_inventory", return_value=(
                "in_stock", {"sku": "test", "item": {"is_active": "true", "product_url": url}}
            )):
                state, info = self.runner.strict_check_inventory("test")
                self.assertEqual(state, expected)
                if state == "in_stock":
                    self.assertEqual(info["buy_url"], url)

    def test_error_and_out_of_stock_pass_through_unchanged(self):
        for result in (("error", {"http_status": 403}), ("out_of_stock", {"entries": []})):
            with self.subTest(result=result), patch.object(self.runner, "_original_check_inventory", return_value=result):
                self.assertEqual(self.runner.strict_check_inventory("test"), result)


if __name__ == "__main__":
    unittest.main()
