"""Exercise the real runner and notification paths against an in-memory GitHub."""

import contextlib
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import importlib.util
import io
import os
from pathlib import Path
import sys
import unittest
import urllib.error
from unittest.mock import patch


class NotificationTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parent
        spec = importlib.util.spec_from_file_location("notification_tracker", root / "tracker.py")
        self.tracker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tracker)
        spec = importlib.util.spec_from_file_location("notification_runner", root / "adaptive_runner.py")
        runner = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"tracker": self.tracker}):
            spec.loader.exec_module(runner)
        self.clock = datetime(2026, 12, 4, tzinfo=timezone.utc)
        self.issues = [
            {"number": 12, "title": self.tracker.STATE_TITLE, "state": "closed",
             "body": "```json\n{}\n```"},
            {"number": 348, "title": self.tracker.HEALTH_TITLE, "state": "open", "body": "old incident"},
            {"number": 6, "title": self.tracker.PREALERT_TITLE, "state": "open", "body": "old signal"},
        ]
        self.writes = []
        self.lose_create_response = False
        self.fail_post_delivery_save = False

    def github(self, method, path, payload=None):
        if method == "GET" and path.startswith("/issues?"):
            return deepcopy(list(reversed(self.issues)))
        if method == "POST" and path == "/issues":
            issue = dict(payload, number=max(x["number"] for x in self.issues) + 1, state="open")
            self.issues.append(issue)
            self.writes.append((method, path, deepcopy(payload)))
            if self.lose_create_response:
                self.lose_create_response = False
                raise TimeoutError("response lost after server created the issue")
            return deepcopy(issue)
        if method == "PATCH" and path == "/issues/12":
            if self.fail_post_delivery_save and self.alerts():
                self.fail_post_delivery_save = False
                raise RuntimeError("state write failed after alert")
            self.issues[0].update(payload)
            self.writes.append((method, path, deepcopy(payload)))
            return deepcopy(self.issues[0])
        self.fail(f"Unexpected notification/mutation: {method} {path} {payload}")

    @staticmethod
    def stock(url="https://store.example.invalid/buy", active="true"):
        return {"success": True, "listMap": [{"is_active": active, "product_url": url}]}

    @staticmethod
    def error(status=403):
        return urllib.error.HTTPError("https://example.invalid/inventory", status, "fixture", {}, None)

    def cycle(self, payload, product=None):
        # A fresh main() call simulates a replacement workflow with persisted
        # state, including elapsed cooldowns; no HTTP calls or sleeps occur.
        self.clock += timedelta(minutes=15)
        t = self.tracker
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"CHECKS_PER_RUN": "1", "GITHUB_REPOSITORY_OWNER": "test-owner"}))
            stack.enter_context(patch.object(t, "now", return_value=self.clock))
            stack.enter_context(patch.object(t, "github_request", side_effect=self.github))
            stack.enter_context(patch.object(t, "discover_product", return_value=(product, None)))
            stack.enter_context(patch.object(t, "check_product_page", return_value=(None, None)))
            stack.enter_context(patch.object(t.time, "sleep", side_effect=AssertionError("unexpected sleep")))
            stack.enter_context(patch.object(t.urllib.request, "urlopen", side_effect=AssertionError("network forbidden")))
            if isinstance(payload, Exception):
                stack.enter_context(patch.object(t, "request_json", side_effect=payload))
            else:
                stack.enter_context(patch.object(t, "request_json", return_value=payload))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            t.main()

    def alerts(self):
        return [x for x in self.issues if x["title"] == self.tracker.STOCK_TITLE]

    def test_error_recovery_flapping_never_creates_or_closes_alert_issues(self):
        for _ in range(4):
            for payload in (self.error(), self.stock(active="false"), self.stock(active="false")):
                self.cycle(payload)
        self.assertEqual(len(self.issues), 3)
        self.assertTrue(self.writes)
        self.assertTrue(all(method == "PATCH" and path == "/issues/12" for method, path, _ in self.writes))
        self.assertEqual([x["state"] for x in self.issues[1:]], ["open", "open"])

    def test_backend_change_and_empty_inventory_are_silent(self):
        self.cycle(self.stock(active="false"), {"sku": "OLD-SKU"})
        self.cycle({"success": True, "listMap": []}, {"sku": "NEW-SKU"})
        self.assertEqual(len(self.issues), 3)
        self.assertTrue(all(method == "PATCH" for method, _, _ in self.writes))

    def test_only_positive_inventory_with_a_purchase_url_notifies(self):
        for payload in (self.stock(active="false"), self.stock(url=""),
                        self.stock(url="javascript:alert(1)"), self.stock(url="https://"),
                        {"success": True, "listMap": []}, self.error(429)):
            self.cycle(payload)
        self.assertFalse(self.alerts())
        self.cycle(self.stock())
        self.assertEqual(len(self.alerts()), 1)
        alert = self.alerts()[0]
        self.assertNotIn("assignees", alert)
        self.assertEqual(alert["body"].count("@test-owner"), 1)
        self.assertIn("https://store.example.invalid/buy", alert["body"])

    def test_restarts_errors_and_inconclusive_results_do_not_repeat_stock_alert(self):
        self.cycle(self.stock())
        for payload in (self.stock(), self.error(), self.stock(),
                        self.stock(url=""), self.stock(url=""), self.stock(),
                        {"success": True, "listMap": []}, self.stock(),
                        self.stock(active="false"), self.stock()):
            self.cycle(payload)
        self.assertEqual(len(self.alerts()), 1)

    def test_confirmed_oos_rearms_without_closing_then_next_restock_notifies(self):
        self.cycle(self.stock())
        first = deepcopy(self.alerts()[0])
        self.cycle(self.stock(active="false"))
        self.cycle(self.stock(active="false"))
        self.assertEqual(self.alerts(), [first])
        self.cycle(self.stock())
        self.assertEqual(len(self.alerts()), 2)
        self.assertEqual(self.alerts()[0], first)

    def test_lost_create_response_is_deduplicated_after_restart(self):
        self.lose_create_response = True
        self.cycle(self.stock())
        self.cycle(self.stock())
        self.assertEqual(len(self.alerts()), 1)

    def test_state_write_failure_after_delivery_does_not_repeat_alert(self):
        self.fail_post_delivery_save = True
        with self.assertRaisesRegex(RuntimeError, "state write failed"):
            self.cycle(self.stock())
        self.cycle(self.stock())
        self.assertEqual(len(self.alerts()), 1)

    def test_direct_alert_call_cannot_bypass_stock_and_url_checks(self):
        with patch.object(self.tracker, "github_request", side_effect=AssertionError("must not notify")), \
             contextlib.redirect_stdout(io.StringIO()):
            for item in ({}, {"is_active": True},
                         {"is_active": False, "product_url": "https://example.invalid/buy"}):
                self.assertIsNone(self.tracker.stock_alert({"item": item}, "event"))


if __name__ == "__main__":
    unittest.main()
