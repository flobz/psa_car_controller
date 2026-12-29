import threading
import time
import unittest
from unittest import mock
from unittest.mock import MagicMock

from requests import ReadTimeout

from psa_car_controller.psa.RemoteClient import MQTT_START_RETRY_MAX_DELAY, MQTT_START_RETRY_MIN_DELAY, \
    MQTT_START_RETRY_OTP_DELAY

from tests.test_refresh_remote_token import get_remote_client


class TestMqttStartRetry(unittest.TestCase):
    """start() failing because the PSA servers do not answer: it must be retried later."""

    def setUp(self):
        self.remote_client = get_remote_client()
        self.remote_client.vehicles_list = []
        self.remote_client.load_otp = MagicMock(return_value=True)
        self.timer = mock.patch("psa_car_controller.psa.RemoteClient.threading.Timer").start()
        self.mqtt = mock.patch("psa_car_controller.psa.RemoteClient.mqtt.Client").start()
        self.addCleanup(mock.patch.stopall)

    def fire_retry(self):
        self.remote_client._retry_start(self.remote_client._start_generation)

    def test_failed_token_refresh_schedules_a_retry(self):
        self.remote_client._refresh_remote_token = MagicMock(return_value=False)
        self.assertFalse(self.remote_client.start())
        self.timer.assert_called_once_with(MQTT_START_RETRY_MIN_DELAY, self.remote_client._retry_start,
                                           (self.remote_client._start_generation,))
        self.timer.return_value.start.assert_called_once()

    def test_failed_connect_schedules_a_retry(self):
        self.remote_client._refresh_remote_token = MagicMock(return_value=True)
        self.mqtt.return_value.connect.side_effect = TimeoutError("timed out")
        self.assertFalse(self.remote_client.start())
        self.timer.assert_called_once()

    def test_retry_delay_doubles_up_to_the_max(self):
        self.remote_client._refresh_remote_token = MagicMock(return_value=False)
        self.remote_client.start()
        for _ in range(9):
            self.fire_retry()
        delays = [call.args[0] for call in self.timer.call_args_list]
        self.assertEqual(delays[:3], [MQTT_START_RETRY_MIN_DELAY, MQTT_START_RETRY_MIN_DELAY * 2,
                                      MQTT_START_RETRY_MIN_DELAY * 4])
        self.assertEqual(delays[-1], MQTT_START_RETRY_MAX_DELAY)

    def test_success_resets_the_delay_and_schedules_nothing(self):
        self.remote_client._refresh_remote_token = MagicMock(return_value=False)
        self.remote_client.start()
        self.remote_client._refresh_remote_token = MagicMock(return_value=True)
        self.timer.reset_mock()
        self.remote_client._RemoteClient__keep_mqtt = MagicMock()
        self.fire_retry()
        self.timer.assert_not_called()
        self.assertEqual(self.remote_client.start_retry_delay, MQTT_START_RETRY_MIN_DELAY)

    def test_stop_cancels_the_retry(self):
        self.remote_client._refresh_remote_token = MagicMock(return_value=False)
        self.remote_client.start()
        generation = self.remote_client._start_generation
        self.remote_client.stop()
        self.timer.return_value.cancel.assert_called()
        self.timer.reset_mock()
        self.mqtt.reset_mock()
        self.remote_client._retry_start(generation)  # its timer had already fired when stop() cancelled it
        self.mqtt.assert_not_called()
        self.timer.assert_not_called()

    def run_retry_during_a_restart(self, retry_result):
        """A retry is waiting for the PSA servers when the user finishes the OTP step (stop then start)."""
        in_refresh, release = threading.Event(), threading.Event()
        self.remote_client._refresh_remote_token = MagicMock(return_value=False)
        self.remote_client.start()
        self.timer.reset_mock()
        self.mqtt.reset_mock()
        self.mqtt.side_effect = lambda **kwargs: MagicMock()
        self.remote_client._RemoteClient__keep_mqtt = MagicMock()

        def slow_refresh():
            if threading.current_thread() is retry:
                in_refresh.set()
                release.wait(5)
                return retry_result
            return True

        def restart():
            self.remote_client.stop()
            self.remote_client.start()

        self.remote_client._refresh_remote_token = slow_refresh
        generation = self.remote_client._start_generation
        retry = threading.Thread(target=self.remote_client._retry_start, args=(generation,))
        retry.start()
        self.assertTrue(in_refresh.wait(5))
        retry_client = self.remote_client.mqtt_client
        user = threading.Thread(target=restart)
        user.start()
        deadline = time.monotonic() + 5
        while self.remote_client._start_generation == generation:
            if time.monotonic() > deadline:
                release.set()
                self.fail("stop() did not change the start generation")
            time.sleep(0.01)
        release.set()
        retry.join(5)
        user.join(5)
        self.assertFalse(retry.is_alive() or user.is_alive())
        return retry_client

    def test_retry_overlapping_a_restart_leaves_a_single_client(self):
        for retry_result in (True, False):
            with self.subTest(retry_result=retry_result):
                retry_client = self.run_retry_during_a_restart(retry_result)
                retry_client.connect.assert_not_called()
                self.assertIsNot(retry_client, self.remote_client.mqtt_client)
                self.remote_client.mqtt_client.connect.assert_called_once()
                self.remote_client.mqtt_client.loop_start.assert_called_once()
                self.remote_client._RemoteClient__keep_mqtt.assert_called_once()
                self.timer.assert_not_called()

    def run_retries_for_a_day(self):
        now = 0
        delays = []
        self.remote_client.start()
        while now < 24 * 3600:
            delays.append(self.timer.call_args.args[0])
            now += delays[-1]
            self.fire_retry()
        return delays

    def test_outage_without_refresh_token_leaves_otp_codes_for_the_user(self):
        self.remote_client.remoteCredentials.refresh_token = None
        self.remote_client.manager.post.side_effect = ReadTimeout("PSA down")
        self.remote_client.get_otp_code = MagicMock(return_value="code")
        delays = self.run_retries_for_a_day()
        self.assertEqual({MQTT_START_RETRY_OTP_DELAY}, set(delays))
        self.assertLessEqual(self.remote_client.get_otp_code.call_count, 4)

    def test_outage_with_a_refresh_token_uses_no_otp_code(self):
        self.remote_client.manager.post.side_effect = ReadTimeout("PSA down")
        self.remote_client.get_otp_code = MagicMock(return_value="code")
        delays = self.run_retries_for_a_day()
        self.assertEqual(MQTT_START_RETRY_MAX_DELAY, max(delays))
        self.remote_client.get_otp_code.assert_not_called()

    def test_failed_connect_after_an_otp_code_is_retried_soon(self):
        # the OTP code gave a remote token, the next attempt does not need another code
        self.remote_client.remoteCredentials.refresh_token = None
        self.remote_client.manager.post.return_value.json.return_value = {"access_token": "a", "refresh_token": "r"}
        self.remote_client.get_otp_code = MagicMock(return_value="code")
        self.mqtt.return_value.connect.side_effect = TimeoutError("timed out")
        self.assertFalse(self.remote_client.start())
        self.remote_client.get_otp_code.assert_called_once()
        self.assertEqual(MQTT_START_RETRY_MIN_DELAY, self.timer.call_args.args[0])

    def test_no_otp_config_schedules_nothing(self):
        self.remote_client.load_otp = MagicMock(return_value=False)
        self.assertFalse(self.remote_client.start())
        self.timer.assert_not_called()
