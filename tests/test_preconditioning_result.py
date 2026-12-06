import unittest
from unittest.mock import Mock

import paho.mqtt.client as mqtt

from tests.utils import get_rc


class TestPreconditioningResult(unittest.TestCase):
    def setUp(self):
        self.remote = get_rc()
        self.remote.account_info.get_mqtt_customer_id.return_value = "customer"
        self.remote.remoteCredentials = Mock(access_token="test-token")
        self.remote.mqtt_client = Mock()
        self.remote._refresh_remote_token = Mock(return_value=True)

    def test_token_failure_prevents_submission(self):
        self.remote._refresh_remote_token.return_value = False
        self.assertFalse(self.remote.preconditioning("vin", True))
        self.remote.mqtt_client.publish.assert_not_called()

    def test_disconnected_client_reports_failure(self):
        self.remote.mqtt_client.publish.return_value.rc = mqtt.MQTT_ERR_NO_CONN
        self.assertFalse(self.remote.preconditioning("vin", True))
        self.assertIsNone(self.remote.last_request)

    def test_queued_command_reports_submission(self):
        self.remote.mqtt_client.publish.return_value.rc = mqtt.MQTT_ERR_SUCCESS
        self.assertTrue(self.remote.preconditioning("vin", True))
        self.assertIsNotNone(self.remote.last_request)
