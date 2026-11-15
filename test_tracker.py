import contextlib
import io
import os
import unittest
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

import tracker


class TrackerTests(unittest.TestCase):
    def cycle(self, state, result):
        saved, closed = [], []
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"CHECKS_PER_RUN": "1"}))
            stack.enter_context(patch.object(tracker, "load_state", return_value=deepcopy(state)))
            stack.enter_context(patch.object(tracker, "save_state", side_effect=lambda s: saved.append(deepcopy(s))))
            inventory = stack.enter_context(patch.object(tracker, "check_inventory", return_value=result))
            stack.enter_context(patch.object(tracker, "discover_product", return_value=(None, {})))
            page = stack.enter_context(patch.object(tracker, "check_product_page", return_value=(None, {"http_status": 403, "retry_after": 3600})))
            stack.enter_context(patch.object(tracker, "close_alert_issue", side_effect=closed.append))
            stack.enter_context(patch.object(tracker, "health_alert"))
            stock = stack.enter_context(patch.object(tracker, "stock_alert"))
            stack.enter_context(patch.object(tracker, "backend_change_alert"))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            tracker.main()
        return saved, closed, inventory, page, stock

    def test_retry_after_is_not_capped(self):
        self.assertEqual(tracker.error_cooldown(1, {"http_status": 403, "retry_after": 3600}), 3600)
        self.assertEqual([tracker.error_cooldown(n, {"http_status": 403}) for n in (1, 2, 3, 4)], [300, 600, 900, 900])

    def test_persisted_deadlines_do_not_round_down(self):
        current = tracker.now().replace(microsecond=900000)
        with patch.object(tracker, "now", return_value=current):
            saved, *_ = self.cycle({}, ("error", {"http_status": 403, "retry_after": 3600}))
        self.assertEqual(tracker.parse_iso(saved[-1]["cooldown_until"]), current + timedelta(seconds=3600))
        self.assertEqual(tracker.parse_iso(saved[-1]["product-page_next_allowed_at"]), current + timedelta(seconds=3600))

    def test_recovery_survives_restart_and_relapse(self):
        saved, closed, *_ = self.cycle({"inventory_error_streak": 1}, ("out_of_stock", {}))
        first = saved[-1]
        self.assertNotIn(tracker.HEALTH_TITLE, closed)
        self.assertGreater((tracker.parse_iso(first["cooldown_until"]) - tracker.now()).total_seconds(), 295)
        self.assertEqual(first["recovery_successes"], 1)
        self.assertEqual(first["inventory_error_streak"], 1)
        first["cooldown_until"] = None
        saved, closed, *_ = self.cycle(first, ("error", {"http_status": 403}))
        self.assertEqual(saved[-1]["inventory_error_streak"], 2)
        self.assertEqual(saved[-1]["recovery_successes"], 0)
        saved, closed, *_ = self.cycle(first, ("out_of_stock", {}))
        self.assertEqual(saved[-1]["inventory_error_streak"], 0)
        self.assertIn(tracker.HEALTH_TITLE, closed)

    def test_cooldowns_skip_requests_across_runs(self):
        future = (tracker.now() + timedelta(hours=1)).isoformat()
        _, _, inventory, page, _ = self.cycle({"cooldown_until": future, "product-page_next_allowed_at": future}, ("out_of_stock", {}))
        inventory.assert_not_called()
        page.assert_not_called()

    def test_circuit_saved_before_fallback(self):
        saved, *_ = self.cycle({}, ("error", {"http_status": 403}))
        self.assertEqual(saved[1]["inventory_error_streak"], 1)
        self.assertIsNotNone(saved[1]["cooldown_until"])

    def test_stock_alert_is_immediate_during_recovery(self):
        saved, _, _, _, stock = self.cycle({"inventory_error_streak": 2}, ("in_stock", {"sku": "test"}))
        stock.assert_called_once()
        self.assertEqual(saved[-1]["inventory_error_streak"], 0)

    def test_issue_pagination_and_lookup_failure(self):
        with patch.object(tracker, "github_request", side_effect=[[{"number": n} for n in range(100)], [{"number": 101}]]) as request:
            self.assertEqual(len(tracker.all_issues()), 101)
            self.assertIn("page=2", request.call_args.args[1])
        with patch.object(tracker, "github_request", side_effect=RuntimeError("unavailable")):
            with self.assertRaises(RuntimeError):
                tracker.load_state()

    def test_empty_inventory_does_not_enable_burst_during_recovery(self):
        saved, closed, *_ = self.cycle(
            {"inventory_error_streak": 2, "recovery_successes": 1,
             "inventory_probe_seconds": 600}, ("empty", {}))
        state = saved[-1]
        self.assertEqual(state["inventory_error_streak"], 2)
        self.assertEqual(state["recovery_successes"], 0)
        self.assertEqual(state["burst_left"], 0)
        self.assertGreater((tracker.parse_iso(state["cooldown_until"]) - tracker.now()).total_seconds(), 595)
        self.assertNotIn(tracker.HEALTH_TITLE, closed)

    def test_fallback_saves_current_recovery_state(self):
        saved, *_ = self.cycle({"inventory_error_streak": 1}, ("out_of_stock", {}))
        fallback_save = next(s for s in saved if "product-page_next_allowed_at" in s)
        self.assertEqual(fallback_save["recovery_successes"], 1)
        self.assertIsNotNone(fallback_save["cooldown_until"])

    def test_source_cooldown_is_saved_and_respected_next_run(self):
        saved, *_ = self.cycle({}, ("out_of_stock", {}))
        saved_again, _, inventory, page, _ = self.cycle(saved[-1], ("out_of_stock", {}))
        inventory.assert_called_once()
        page.assert_not_called()
        self.assertEqual(saved_again[-1]["product-page_next_allowed_at"], saved[-1]["product-page_next_allowed_at"])

    def test_state_write_failures_are_not_silenced(self):
        with patch.object(tracker, "find_issue", return_value={"number": 12}), \
             patch.object(tracker, "github_request", side_effect=RuntimeError("write failed")):
            with self.assertRaisesRegex(RuntimeError, "write failed"):
                tracker.save_state({"inventory_error_streak": 1})
        with patch.object(tracker, "find_issue", return_value=None), \
             patch.object(tracker, "create_issue", return_value=None):
            with self.assertRaisesRegex(RuntimeError, "Could not persist"):
                tracker.save_state({})

    def test_failed_circuit_save_stops_before_alert_and_fallback(self):
        def fail_on_inventory_error(state):
            if state.get("inventory_error_streak"):
                raise RuntimeError("write failed")
        with patch.dict(os.environ, {"CHECKS_PER_RUN": "7"}), \
             patch.object(tracker, "load_state", return_value={}), \
             patch.object(tracker, "discover_product", return_value=(None, None)), \
             patch.object(tracker, "check_inventory", return_value=("error", {"http_status": 403})) as inventory, \
             patch.object(tracker, "save_state", side_effect=fail_on_inventory_error), \
             patch.object(tracker, "health_alert") as health, \
             patch.object(tracker, "check_product_page") as page, \
             contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "write failed"):
                tracker.main()
        inventory.assert_called_once()
        health.assert_not_called()
        page.assert_not_called()

    def test_recovery_checkpoint_precedes_failing_alert_lookup(self):
        saved = []
        with patch.dict(os.environ, {"CHECKS_PER_RUN": "1"}), \
             patch.object(tracker, "load_state", return_value={"inventory_error_streak": 1}), \
             patch.object(tracker, "discover_product", return_value=(None, None)), \
             patch.object(tracker, "check_inventory", return_value=("out_of_stock", {})), \
             patch.object(tracker, "save_state", side_effect=lambda s: saved.append(deepcopy(s))), \
             patch.object(tracker, "close_alert_issue", side_effect=RuntimeError("lookup failed")), \
             contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "lookup failed"):
                tracker.main()
        self.assertEqual(saved[-1]["recovery_successes"], 1)
        self.assertIsNotNone(saved[-1]["cooldown_until"])

    def test_multi_cycle_cooldown_and_recovery_across_restarts(self):
        start = tracker.now().replace(microsecond=0)
        current = [start]
        persisted = [{}]
        probe_times = []
        results = iter([("error", {"http_status": 403}),
                        ("out_of_stock", {}), ("out_of_stock", {})])

        def probe(sku):
            probe_times.append((current[0] - start).total_seconds())
            return next(results)

        def sleep(seconds):
            current[0] += timedelta(seconds=seconds)

        with patch.dict(os.environ, {"CHECKS_PER_RUN": "7"}), \
             patch.object(tracker, "now", side_effect=lambda: current[0]), \
             patch.object(tracker.time, "sleep", side_effect=sleep), \
             patch.object(tracker, "mode_interval", return_value=60), \
             patch.object(tracker, "load_state", side_effect=lambda: deepcopy(persisted[0])), \
             patch.object(tracker, "save_state", side_effect=lambda s: persisted.__setitem__(0, deepcopy(s))), \
             patch.object(tracker, "discover_product", return_value=(None, None)), \
             patch.object(tracker, "check_product_page", return_value=(None, None)), \
             patch.object(tracker, "check_inventory", side_effect=probe), \
             patch.object(tracker, "health_alert"), \
             patch.object(tracker, "close_alert_issue") as close, \
             contextlib.redirect_stdout(io.StringIO()):
            tracker.main()
            self.assertEqual(probe_times, [0, 300])
            self.assertEqual(persisted[0]["recovery_successes"], 1)
            self.assertNotIn(tracker.HEALTH_TITLE, [c.args[0] for c in close.call_args_list])
            with patch.dict(os.environ, {"CHECKS_PER_RUN": "3"}):
                tracker.main()
            self.assertEqual(probe_times, [0, 300, 600])
            self.assertEqual(persisted[0]["inventory_error_streak"], 0)
            self.assertIn(tracker.HEALTH_TITLE, [c.args[0] for c in close.call_args_list])


if __name__ == "__main__":
    unittest.main()
