import unittest
from unittest import mock
from unittest.mock import MagicMock

from psa_car_controller.psa.RemoteClient import MQTT_START_RETRY_MAX_DELAY, MQTT_START_RETRY_MIN_DELAY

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

    def test_failed_token_refresh_schedules_a_retry(self):
        self.remote_client._refresh_remote_token = MagicMock(return_value=False)
        self.assertFalse(self.remote_client.start())
        self.timer.assert_called_once_with(MQTT_START_RETRY_MIN_DELAY, self.remote_client._retry_start)
        self.timer.return_value.start.assert_called_once()

    def test_failed_connect_schedules_a_retry(self):
        self.remote_client._refresh_remote_token = MagicMock(return_value=True)
        self.mqtt.return_value.connect.side_effect = TimeoutError("timed out")
        self.assertFalse(self.remote_client.start())
        self.timer.assert_called_once()

    def test_retry_delay_doubles_up_to_the_max(self):
        self.remote_client._refresh_remote_token = MagicMock(return_value=False)
        for _ in range(10):
            self.remote_client.start()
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
        self.remote_client.start()
        self.timer.assert_not_called()
        self.assertEqual(self.remote_client.start_retry_delay, MQTT_START_RETRY_MIN_DELAY)

    def test_stop_cancels_the_retry(self):
        self.remote_client._refresh_remote_token = MagicMock(return_value=False)
        self.remote_client.start()
        self.remote_client.stop()
        self.timer.return_value.cancel.assert_called()
        self.timer.reset_mock()
        self.remote_client._schedule_start_retry()  # e.g. a retry still running when stop() was called
        self.timer.assert_not_called()

    def test_no_otp_config_schedules_nothing(self):
        self.remote_client.load_otp = MagicMock(return_value=False)
        self.assertFalse(self.remote_client.start())
        self.timer.assert_not_called()
