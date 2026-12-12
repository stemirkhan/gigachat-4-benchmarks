import subprocess
import unittest
from unittest.mock import Mock, call

from frontend.capture import click_ticket


class FirstTicketCapture(unittest.TestCase):
    def test_stale_ref_is_resolved_again_before_clicking(self):
        stale = subprocess.CalledProcessError(1, ["click"], output="Ref e1 not found in the current page snapshot.")
        click = Mock(side_effect=[stale, None])
        snapshot = Mock(side_effect=['- button "Заявка первая" [ref=e1]', '- button "Заявка первая" [ref=e2]'])
        self.assertEqual(click_ticket(snapshot, click, "Заявка первая"), "opened_first_api_ticket_control")
        self.assertEqual(click.call_args_list, [call("click", "e1"), call("click", "e2")])

    def test_disappearing_optional_control_and_real_browser_failure_are_distinct(self):
        stale = subprocess.CalledProcessError(1, ["click"], output="Ref e1 not found in the current page snapshot.")
        snap = Mock(side_effect=['- link "Заказ" [ref=e1]', '- heading "Загрузка"'])
        self.assertEqual(click_ticket(snap, Mock(side_effect=stale), "Заказ"), "first_ticket_control_unavailable")
        failure = subprocess.CalledProcessError(1, ["click"], output="Browser has disconnected")
        with self.assertRaises(subprocess.CalledProcessError):
            click_ticket(Mock(return_value='- link "Заказ" [ref=e1]'), Mock(side_effect=failure), "Заказ")
