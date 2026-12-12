import unittest
from unittest.mock import Mock, patch

from practice_bonus import decide, live_choice


class RemainingAllowance(unittest.TestCase):
    def test_leaves_room_for_the_two_mandatory_swe_tasks(self):
        meters = {name: {"percent": 85, "status": "ok"} for name in ("rolling", "weekly", "monthly")}
        factors = {name: 10 for name in meters}
        self.assertTrue(decide("practice", meters, factors, 1, 0, 100, 1)["accepted"])
        self.assertFalse(decide("practice", meters, factors, 1, 0.6, 100, 1)["accepted"])

    def test_new_allowance_window_or_missing_billing_evidence_does_not_extend_optional_runs(self):
        meters = {name: {"percent": 0, "status": "ok"} for name in ("rolling", "weekly", "monthly")}
        self.assertFalse(decide("swe", meters, {name: 1 for name in meters}, 0.1, 0, 100, 101)["accepted"])
        self.assertFalse(decide("swe", meters, {"weekly": 1}, 0.1, 0, 100, 1)["accepted"])

    def test_optional_telemetry_outage_does_not_block_the_mandatory_phase(self):
        client = Mock()
        client.usage.side_effect = TimeoutError()
        with patch("practice_bonus.time.sleep"):
            result = live_choice("practice", client, Mock(), None, [], [])
        self.assertFalse(result["accepted"])
        self.assertEqual(result["observation_error"], "TimeoutError")
        self.assertEqual(client.usage.call_count, 3)


if __name__ == "__main__":
    unittest.main()
