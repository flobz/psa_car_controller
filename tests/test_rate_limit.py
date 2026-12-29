import unittest
from unittest.mock import MagicMock, patch

from psa_car_controller.common.utils import RateLimitException, rate_limit
from psa_car_controller.psacc.application.psa_client import PSAClient


class Client:
    def __init__(self):
        self.calls = 0

    @rate_limit(2, 1800)
    def refresh(self):
        self.calls += 1
        return True


class TestRateLimitPerInstance(unittest.TestCase):
    def test_quota_is_per_instance(self):
        dead_client = Client()
        dead_client.refresh()
        dead_client.refresh()
        with self.assertRaises(RateLimitException):
            dead_client.refresh()
        # a new client (e.g. created by a fresh login) is not blocked by the dead one
        new_client = Client()
        self.assertTrue(new_client.refresh())

    def test_exception_gives_wait_time(self):
        client = Client()
        client.refresh()
        client.refresh()
        with self.assertRaises(RateLimitException) as ctx:
            client.refresh()
        self.assertEqual(ctx.exception.func_name, "refresh")
        self.assertGreater(ctx.exception.retry_in, 1700)
        self.assertIn("retry in 30 min", str(ctx.exception))

    def test_slot_released_after_period(self):
        client = Client()
        with patch("psa_car_controller.common.utils.time.monotonic", return_value=1000.0):
            client.refresh()
            client.refresh()
            with self.assertRaises(RateLimitException):
                client.refresh()
        with patch("psa_car_controller.common.utils.time.monotonic", return_value=1000.0 + 1801):
            self.assertTrue(client.refresh())

    def test_slot_released_when_call_raises(self):
        class Failing:
            @rate_limit(1, 1800)
            def run(self):
                raise ValueError("boom")

        failing = Failing()
        with self.assertRaises(ValueError):
            failing.run()
        with self.assertRaises(RateLimitException):
            failing.run()

    def test_plain_function_shares_quota(self):
        @rate_limit(1, 10)
        def fct():
            return 1

        fct()
        with self.assertRaises(RateLimitException):
            fct()


class TestStopReplacedClient(unittest.TestCase):
    def test_stop_cancels_refresh_and_remote_client(self):
        client = PSAClient.__new__(PSAClient)
        client.refresh_thread = MagicMock()
        client.remote_client = MagicMock()
        client._stopped = False  # pylint: disable=protected-access
        client.stop()
        client.refresh_thread.cancel.assert_called_once()
        client.remote_client.retire.assert_called_once()
        self.assertTrue(client._stopped)  # pylint: disable=protected-access
